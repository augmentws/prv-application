import io
import json
import uuid
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest
from conftest import TestingSessionLocal, create_client_tenant
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_classification_scoring import approved_version_fixture

import app.analysis_task_batch_set_runs as batch_set_runs
import app.analysis_task_batch_sets as batch_sets
from app import review_batches
from app.analysis_task_skills import ensure_standard_analysis_task_skills
from app.analysis_tasks import append_analysis_task_version, publish_analysis_task_version
from app.classification_scoring import create_scoring_run, prepare_scoring
from app.config import get_settings
from app.job_executions import (
    ANALYSIS_TASK_BATCH_SET_RUN_JOB_TYPE,
    CLASSIFICATION_SCORING_RUN_JOB_TYPE,
    REVIEW_BATCH_MATERIALIZATION_JOB_TYPE,
    transition_job_execution,
)
from app.main import app
from app.matter_definitions import append_matter_definition_revision
from app.models import (
    AnalysisInputManifest,
    AnalysisTaskBatchSet,
    AnalysisTaskBatchSetRun,
    AnalysisTaskBatchSetRunChild,
    AuditRecord,
    ClassificationModelConfiguration,
    ClassificationTrainingJob,
    Matter,
    MatterAnalysisTaskVersion,
    MatterDefinition,
    MatterDefinitionAssessmentQuery,
    MatterDefinitionAssessmentQuestion,
    MatterDefinitionAssessmentRun,
    MatterDocument,
    MatterEmbeddingJob,
    MatterEntity,
    MatterEntityDomain,
    MatterEntityRelationship,
    MetadataDefinition,
    Notification,
    ReviewBatch,
    ReviewBatchDocument,
    ReviewBatchReviewerCoding,
    ReviewBatchRun,
    ReviewBatchRunDocument,
    ReviewBatchRunValue,
    ReviewProgram,
    ReviewProgramAction,
    ReviewProgramChild,
    ReviewProgramEvent,
    ReviewProgramRun,
    ReviewProgramStageAttempt,
    ReviewProgramVersion,
    SearchIndexGeneration,
    Tenant,
    WorkflowRun,
    utcnow,
)
from app.rbac_manifest import SYSTEM_ROLE_BY_KEY
from app.review_programs import (
    _QA_COVERAGE_PROFILE_PURPOSES,
    ReviewProgramError,
    _action_contract,
    _activate_stage_by_key,
    _alignment_status,
    _archive_classifier_positive_coverage_children_for_retry,
    _classifier_positive_class_keys,
    _classifier_positive_coverage_failure_is_tolerable,
    _classifier_positive_coverage_minimum_confidence,
    _classifier_positive_coverage_population_count,
    _classifier_positive_coverage_retry_input,
    _classifier_training_definition_ids,
    _completed_human_review_document_ids_by_definition,
    _current_usable_qa_results,
    _final_alignment_population_ids,
    _final_alignment_report_requires_recalculation,
    _final_alignment_source_status,
    _is_usable_qa_coding_result,
    _latest_definition_assessment,
    _negative_population_qc_failure_is_tolerable,
    _refresh_issue_support_action_contract,
    _resolve_all_model_code_field_counts,
    _resume_classifier_positive_coverage_retry,
    _resume_negative_population_qc_launch_failure,
    _review_program_failure_allows_retry,
    _training_label_count_preview,
    _wilson_interval,
    cancel_review_program_discovery_children,
    link_review_program_child,
    materialize_review_program_negative_population_qc_inventory,
    project_review_program_classifier_scoring_terminal,
    project_review_program_classifier_training_terminal,
    project_review_program_qa_compilation_terminal,
)
from app.review_workflow_templates import (
    FIRST_PASS_REVIEW,
    FIRST_PASS_REVIEW_V1,
    PRIVILEGE_REVIEW,
    PRIVILEGE_REVIEW_V1,
    get_review_workflow_template,
)
from app.reviewer_coding import ReviewerFieldReplacement, append_reviewer_coding_revision
from app.routers.review_programs import (
    _alignment_codings,
    _classifier_population_source_value,
    _human_population_source_value,
    _qa_result_field_values,
)
from app.schemas import ReviewProgramNegativePopulationQCSetup
from app.standard_skills import ensure_standard_assessment_skills
from tests.test_review_batches import add_documents


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def login(client: TestClient, email: str, password: str) -> str:
    response = client.post("/v1/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def review_program_workspace(client: TestClient, root_token: str) -> tuple[dict, dict, dict, str]:
    parent_tenant_id = create_client_tenant(client, root_token)
    slug = f"review-program-{uuid.uuid4().hex[:10]}"
    password = "review-program-admin-password"
    tenant_response = client.post(
        "/v1/tenants",
        headers=auth(root_token),
        json={
            "parent_tenant_id": parent_tenant_id,
            "slug": slug,
            "name": "Review Program Tenant",
            "initial_admin": {
                "email": f"{slug}@example.com",
                "display_name": "Review Program Admin",
                "password": password,
            },
        },
    )
    assert tenant_response.status_code == 201, tenant_response.text
    created = tenant_response.json()
    token = login(client, created["initial_admin"]["email"], password)
    client_response = client.post(
        f"/v1/tenants/{created['tenant']['id']}/clients",
        headers=auth(token),
        json={"name": "Review Program Client"},
    )
    assert client_response.status_code == 201, client_response.text
    matter_response = client.post(
        f"/v1/clients/{client_response.json()['id']}/matters",
        headers=auth(token),
        json={"name": "Review Program Matter"},
    )
    assert matter_response.status_code == 201, matter_response.text
    return created, client_response.json(), matter_response.json(), token


def enable_definition_assessments(matter_id: str, root_admin) -> None:
    with TestingSessionLocal() as db:
        root = db.scalar(select(Tenant).where(Tenant.id == root_admin.tenant_id))
        assert root is not None
        ensure_standard_assessment_skills(db, root, db.merge(root_admin))
        ensure_standard_analysis_task_skills(db, root, db.merge(root_admin))
        db.add(
            SearchIndexGeneration(
                matter_id=uuid.UUID(matter_id),
                generation=1,
                index_name=f"test-review-program-{matter_id}-v1",
                alias_name=f"test-review-program-{matter_id}",
                schema_hash="a" * 64,
                status="ACTIVE",
                schema_snapshot={},
            )
        )
        db.commit()


def prepared_manifest_document_ids(prepared) -> list[uuid.UUID]:
    table = pq.read_table(io.BytesIO(prepared.content), columns=["matter_document_id"])
    return [uuid.UUID(value) for value in table.column("matter_document_id").to_pylist()]


def complete_discovery_profile_child(
    db,
    *,
    child: AnalysisTaskBatchSetRunChild,
    destination_id: uuid.UUID,
    value: bool,
    fail: bool = False,
) -> None:
    launched = batch_set_runs.launch_child(db, child.id)
    review_run = db.get(ReviewBatchRun, launched.child_run_id)
    workflow = db.get(WorkflowRun, launched.workflow_record_id)
    assert review_run is not None and workflow is not None
    if fail:
        review_run.status = "FAILED"
        review_run.error_message = "Synthetic provider failure"
        review_run.completed_at = utcnow()
        workflow.status = "FAILED"
        workflow.error_message = review_run.error_message
        workflow.completed_at = utcnow()
        child.status = "FAILED"
        child.error_message = review_run.error_message
        child.completed_at = utcnow()
        return
    document_ids = list(
        db.scalars(
            select(ReviewBatchDocument.matter_document_id)
            .where(ReviewBatchDocument.review_batch_id == child.review_batch_id)
            .order_by(ReviewBatchDocument.sequence_number)
        )
    )
    for document_id in document_ids:
        run_document = db.get(
            ReviewBatchRunDocument,
            (review_run.id, document_id),
        )
        assert run_document is not None
        run_document.status = "COMPLETED"
        run_document.completed_at = utcnow()
        db.add(
            ReviewBatchRunValue(
                review_batch_run_id=review_run.id,
                matter_document_id=document_id,
                metadata_definition_id=destination_id,
                value_ordinal=0,
                value_boolean=value,
            )
        )
    review_run.status = "COMPLETED"
    review_run.processed_document_count = len(document_ids)
    review_run.completed_at = utcnow()
    workflow.status = "COMPLETED"
    workflow.request_count = len(document_ids)
    workflow.input_tokens = len(document_ids) * 10
    workflow.output_tokens = len(document_ids) * 2
    workflow.completed_at = utcnow()
    child.status = "COMPLETED"
    child.completed_at = utcnow()


def complete_discovery_profile_run(
    db,
    *,
    profile_run: AnalysisTaskBatchSetRun,
    destination_id: uuid.UUID,
    value: bool,
    failed_child_ordinal: int | None = None,
) -> None:
    transition_job_execution(
        db,
        job_type=ANALYSIS_TASK_BATCH_SET_RUN_JOB_TYPE,
        job_id=profile_run.id,
        status="RUNNING",
    )
    children = list(
        db.scalars(
            select(AnalysisTaskBatchSetRunChild)
            .where(AnalysisTaskBatchSetRunChild.batch_set_run_id == profile_run.id)
            .order_by(AnalysisTaskBatchSetRunChild.ordinal)
        )
    )
    for child in children:
        complete_discovery_profile_child(
            db,
            child=child,
            destination_id=destination_id,
            value=value,
            fail=child.ordinal == failed_child_ordinal,
        )
    batch_set_runs.complete_batch_set_run(db, profile_run.id)


def test_first_pass_template_contract_locks_batching_policy() -> None:
    template = get_review_workflow_template("FIRST_PASS_REVIEW")
    assert template is FIRST_PASS_REVIEW
    assert [phase.ordinal for phase in template.phases] == [1, 2, 3, 4, 5]
    assert len(template.content_hash) == 64
    assert {stage.key for stage in template.stages if stage.batching_policy == "AD_HOC_BATCH"} == {
        "DEFINITION_ASSESSMENT",
        "DISAGREEMENT_REVIEW",
        "CLASSIFIER_POSITIVE_COVERAGE",
        "NO_CODE_QC",
    }
    assert {stage.key for stage in template.stages if stage.batching_policy == "WHOLE_MATTER"} == {
        "WHOLE_COLLECTION_SCORING"
    }
    discovery = next(stage for stage in template.stages if stage.key == "DISCOVERY_QA")
    assert discovery.batching_policy == "PARTITIONED_SET"
    assert discovery.requires_human_gate is True
    legacy = get_review_workflow_template("FIRST_PASS_REVIEW", version=1)
    assert legacy is FIRST_PASS_REVIEW_V1
    assert (
        next(stage for stage in legacy.stages if stage.key == "CLASSIFIER_POSITIVE_COVERAGE").batching_policy
        == "PARTITIONED_SET"
    )


def test_review_program_permissions_are_assigned_to_expected_roles() -> None:
    assert "review_program.manage" in SYSTEM_ROLE_BY_KEY["MATTER_ADMINISTRATOR"].permission_keys
    assert "review_program.manage" not in SYSTEM_ROLE_BY_KEY["REVIEWER"].permission_keys
    assert "review_program.view" in SYSTEM_ROLE_BY_KEY["REVIEWER"].permission_keys
    assert "review_program.view" in SYSTEM_ROLE_BY_KEY["READ_ONLY"].permission_keys


def test_completed_human_review_exclusions_are_specific_to_target_field(
    client: TestClient,
    root_token: str,
) -> None:
    created, _, matter, _token = review_program_workspace(client, root_token)
    user_id = uuid.UUID(created["initial_admin"]["id"])
    document_ids = [uuid.UUID(value) for value in add_documents(matter["id"], user_id, count=3)]

    with TestingSessionLocal() as db:
        target = db.scalar(
            select(MetadataDefinition).where(
                MetadataDefinition.matter_id == uuid.UUID(matter["id"]),
                MetadataDefinition.key == "privilege",
            )
        )
        assert target is not None
        target_value = next(item["key"] for item in target.allowed_values or [] if item.get("active", True))
        unrelated = MetadataDefinition(
            matter_id=uuid.UUID(matter["id"]),
            key=f"trec_priv_coding_{uuid.uuid4().hex[:8]}",
            display_name="TREC privilege coding",
            type="BOOLEAN",
            cardinality="SINGLE",
            value_source="ASSERTED",
            assertion_policy="IMMEDIATE",
            resolution_policy="EXPLICIT_ONLY",
            searchable=True,
            facetable=True,
            normalize_to_lowercase=False,
            reviewable=True,
            ai_assignable=True,
            status="ACTIVE",
        )
        batch = ReviewBatch(
            matter_id=uuid.UUID(matter["id"]),
            name="Field-specific exclusion test",
            selection_type="EXPLICIT_DOCUMENTS",
            selection_definition={"type": "EXPLICIT_DOCUMENTS"},
            reviewer_value_visibility="OWN_VALUES",
            status="READY",
            search_status="NOT_CONFIGURED",
            workflow_id=f"field-specific-exclusion:{uuid.uuid4()}",
            document_count=len(document_ids),
            created_by_user_id=user_id,
        )
        db.add_all([unrelated, batch])
        db.flush()
        db.add_all(
            ReviewBatchDocument(
                review_batch_id=batch.id,
                matter_document_id=document_id,
                sequence_number=ordinal,
            )
            for ordinal, document_id in enumerate(document_ids, start=1)
        )
        coding = ReviewBatchReviewerCoding(
            review_batch_id=batch.id,
            reviewer_user_id=user_id,
            revision=0,
        )
        db.add(coding)
        db.flush()
        common = {
            "db": db,
            "coding": coding,
            "actor_user_id": user_id,
            "tenant_id": uuid.UUID(created["tenant"]["id"]),
            "matter_id": uuid.UUID(matter["id"]),
        }
        append_reviewer_coding_revision(
            **common,
            matter_document_id=document_ids[0],
            status="COMPLETED",
            field_replacements=(ReviewerFieldReplacement(definition=unrelated, values=(True,)),),
        )
        append_reviewer_coding_revision(
            **common,
            matter_document_id=document_ids[1],
            status="COMPLETED",
            field_replacements=(ReviewerFieldReplacement(definition=target, values=(target_value,)),),
        )
        append_reviewer_coding_revision(
            **common,
            matter_document_id=document_ids[2],
            status="IN_PROGRESS",
            field_replacements=(ReviewerFieldReplacement(definition=target, values=(target_value,)),),
        )
        db.flush()

        excluded = _completed_human_review_document_ids_by_definition(
            db,
            matter_id=uuid.UUID(matter["id"]),
            metadata_definition_ids={target.id, unrelated.id},
        )

    assert excluded[target.id] == {document_ids[1]}
    assert excluded[unrelated.id] == {document_ids[0]}


def test_create_multiple_independent_programs_from_one_template(
    client: TestClient,
    root_token: str,
) -> None:
    created, _, matter, token = review_program_workspace(client, root_token)
    templates = client.get("/v1/review-workflow-templates", headers=auth(token))
    assert templates.status_code == 200, templates.text
    assert [template["key"] for template in templates.json()] == ["FIRST_PASS_REVIEW", "PRIVILEGE_REVIEW"]
    template = next(item for item in templates.json() if item["key"] == "FIRST_PASS_REVIEW")
    assert template["content_hash"] == FIRST_PASS_REVIEW.content_hash
    assert {stage["key"] for stage in template["stages"] if stage["batching_policy"] == "AD_HOC_BATCH"} == {
        "DEFINITION_ASSESSMENT",
        "DISAGREEMENT_REVIEW",
        "CLASSIFIER_POSITIVE_COVERAGE",
        "NO_CODE_QC",
    }

    created_programs = []
    for key, name in (("standard-first-pass", "Standard first pass"), ("privilege-first-pass", "Privilege pass")):
        response = client.post(
            f"/v1/matters/{matter['id']}/review-programs",
            headers=auth(token),
            json={
                "template_key": "FIRST_PASS_REVIEW",
                "key": key,
                "name": name,
                "description": f"Independent guidance for {name}",
            },
        )
        assert response.status_code == 201, response.text
        program = response.json()
        assert program["status"] == "DRAFT"
        assert program["owner_user_id"] == created["initial_admin"]["id"]
        assert program["current_run_id"] is None
        assert program["current_version"]["version"] == 1
        assert program["current_version"]["configuration_stage"] == "MATTER_DEFINITION"
        assert program["current_version"]["template_content_hash"] == FIRST_PASS_REVIEW.content_hash
        created_programs.append(program)

    assert created_programs[0]["id"] != created_programs[1]["id"]
    listing = client.get(f"/v1/matters/{matter['id']}/review-programs", headers=auth(token))
    assert listing.status_code == 200, listing.text
    assert [program["key"] for program in listing.json()] == ["standard-first-pass", "privilege-first-pass"]

    duplicate = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(token),
        json={"key": "standard-first-pass", "name": "Duplicate"},
    )
    assert duplicate.status_code == 409

    with TestingSessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ReviewProgram)) == 2
        assert db.scalar(select(func.count()).select_from(ReviewProgramVersion)) == 2
        audit = db.scalar(
            select(AuditRecord)
            .where(AuditRecord.action == "review_program.created")
            .order_by(AuditRecord.created_at.desc())
        )
        assert audit is not None
        assert audit.details["matter_id"] == matter["id"]


def test_create_privilege_program_freezes_population_and_identity_context(
    client: TestClient,
    root_token: str,
    monkeypatch,
) -> None:
    created, _, matter, token = review_program_workspace(client, root_token)
    user_id = uuid.UUID(created["initial_admin"]["id"])
    document_ids = [uuid.UUID(value) for value in add_documents(matter["id"], user_id, count=3)]

    with TestingSessionLocal() as db:
        target = db.scalar(
            select(MetadataDefinition).where(
                MetadataDefinition.matter_id == uuid.UUID(matter["id"]),
                MetadataDefinition.key == "privilege",
            )
        )
        assert target is not None
        law_firm = MatterEntity(
            matter_id=uuid.UUID(matter["id"]),
            entity_type="ORGANIZATION",
            organization_category="LAW_FIRM",
            display_name="Example Law LLP",
            normalized_name="example law llp",
            status="CONFIRMED",
            created_by_user_id=user_id,
        )
        client_entity = MatterEntity(
            matter_id=uuid.UUID(matter["id"]),
            entity_type="ORGANIZATION",
            organization_category="CORPORATION",
            display_name="Example Client",
            normalized_name="example client",
            status="CONFIRMED",
            created_by_user_id=user_id,
        )
        batch = ReviewBatch(
            matter_id=uuid.UUID(matter["id"]),
            name="Responsive population",
            selection_type="EXPLICIT_DOCUMENTS",
            selection_definition={"type": "EXPLICIT_DOCUMENTS"},
            reviewer_value_visibility="OWN_VALUES",
            status="READY",
            search_status="NOT_CONFIGURED",
            workflow_id=f"privilege-foundation:{uuid.uuid4()}",
            document_count=len(document_ids),
            created_by_user_id=user_id,
        )
        db.add_all([law_firm, client_entity, batch])
        db.flush()
        db.add_all(
            [
                MatterEntity(
                    matter_id=uuid.UUID(matter["id"]),
                    parent_id=law_firm.id,
                    entity_type="ORGANIZATION",
                    display_name="Example Law",
                    normalized_name="example law",
                    created_by_user_id=user_id,
                ),
                MatterEntityDomain(
                    matter_id=uuid.UUID(matter["id"]),
                    entity_id=law_firm.id,
                    domain="examplelaw.com",
                    normalized_domain="examplelaw.com",
                    created_by_user_id=user_id,
                ),
                MatterEntityRelationship(
                    matter_id=uuid.UUID(matter["id"]),
                    source_entity_id=law_firm.id,
                    target_entity_id=client_entity.id,
                    relationship_type="OUTSIDE_COUNSEL_FOR",
                    status="CONFIRMED",
                    created_by_user_id=user_id,
                    decided_by_user_id=user_id,
                    decided_at=utcnow(),
                ),
            ]
        )
        db.add_all(
            ReviewBatchDocument(
                review_batch_id=batch.id,
                matter_document_id=document_id,
                sequence_number=ordinal,
            )
            for ordinal, document_id in enumerate(document_ids, start=1)
        )
        db.commit()
        batch_id = batch.id
        target_id = target.id
        collection_item_by_document = dict(
            db.execute(
                select(MatterDocument.id, MatterDocument.collection_item_id).where(
                    MatterDocument.id.in_(document_ids)
                )
            ).all()
        )

    stored_payloads: dict[str, dict] = {}
    stored_payloads_by_id: dict[uuid.UUID, bytes] = {}

    def store_artifact(**kwargs):
        content = kwargs["content"].read()
        artifact_id = uuid.uuid4()
        stored_payloads[kwargs["artifact_type"].value] = json.loads(content)
        stored_payloads_by_id[artifact_id] = content
        return (
            SimpleNamespace(
                artifact_id=artifact_id,
                content_hash=kwargs["content_hash"],
                byte_length=kwargs["byte_length"],
            ),
            True,
        )

    monkeypatch.setattr("app.privilege_review_programs.store_workflow_artifact", store_artifact)
    response = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(token),
        json={
            "template_key": "PRIVILEGE_REVIEW",
            "key": "production-privilege-review",
            "name": "Production privilege review",
            "privilege_review": {
                "review_batch_ids": [str(batch_id)],
                "target_metadata_definition_id": str(target_id),
                "review_policy": "LLM_THEN_HUMAN",
                "keep_families_together": True,
            },
        },
    )
    assert response.status_code == 201, response.text
    program = response.json()
    assert program["template_key"] == PRIVILEGE_REVIEW.key
    assert program["target_metadata_definition_id"] == str(target_id)
    configuration = program["current_version"]["configuration_snapshot"]["privilege_review"]
    assert configuration["review_population"]["document_count"] == 3
    assert configuration["review_population"]["review_batch_ids"] == [str(batch_id)]
    assert configuration["identity_context"]["required"] is False
    assert configuration["review_policy"] == "LLM_THEN_HUMAN"
    assert stored_payloads["PRIVILEGE_REVIEW_POPULATION"]["document_count"] == 3
    assert len(stored_payloads["PRIVILEGE_REVIEW_POPULATION"]["documents"]) == 3
    assert stored_payloads["PRIVILEGE_IDENTITY_CONTEXT"]["counts"] == {
        "confirmed_entity_count": 2,
        "confirmed_variant_count": 1,
        "confirmed_domain_count": 1,
        "confirmed_relationship_count": 1,
    }

    parent_item_id = collection_item_by_document[document_ids[0]]
    child_item_id = collection_item_by_document[document_ids[1]]
    standalone_item_id = collection_item_by_document[document_ids[2]]
    context_only_item_id = uuid.uuid4()
    family_id = uuid.uuid4()

    def copy_artifact(*, artifact_id, destination, **_kwargs):
        content = stored_payloads_by_id[artifact_id]
        destination.write(content)
        return len(content)

    def relationship_snapshots(*, item_ids, **_kwargs):
        available = {
            parent_item_id: SimpleNamespace(
                item_id=parent_item_id,
                family_id=family_id,
                parent_item_id=None,
                parent_source_item_id=None,
                parent_identifier=None,
                child_item_ids=[child_item_id, context_only_item_id],
                child_source_item_ids=["child-source", "context-source"],
                child_identifiers=["ATT-0001", "ATT-0002"],
            ),
            child_item_id: SimpleNamespace(
                item_id=child_item_id,
                family_id=family_id,
                parent_item_id=parent_item_id,
                parent_source_item_id="parent-source",
                parent_identifier="EMAIL-0001",
                child_item_ids=[],
                child_source_item_ids=[],
                child_identifiers=[],
            ),
            standalone_item_id: SimpleNamespace(
                item_id=standalone_item_id,
                family_id=None,
                parent_item_id=None,
                parent_source_item_id=None,
                parent_identifier=None,
                child_item_ids=[],
                child_source_item_ids=[],
                child_identifiers=[],
            ),
        }
        return {item_id: available[item_id] for item_id in item_ids if item_id in available}

    monkeypatch.setattr("app.privilege_review_programs.copy_workflow_artifact_content", copy_artifact)
    monkeypatch.setattr(
        "app.privilege_review_programs.get_collection_item_relationship_snapshots",
        relationship_snapshots,
    )
    family_response = client.post(
        f"/v1/matters/{matter['id']}/review-programs/{program['id']}/privilege-family-context",
        headers=auth(token),
        json={"expected_program_version_id": program["current_version"]["id"]},
    )
    assert family_response.status_code == 200, family_response.text
    program = family_response.json()
    assert program["current_version"]["version"] == 2
    assert program["current_version"]["configuration_stage"] == "PRIVILEGE_FAMILY_CONTEXT"
    family_configuration = program["current_version"]["configuration_snapshot"]["privilege_review"][
        "family_context"
    ]
    assert family_configuration["coverage_status"] == "COMPLETE"
    assert family_configuration["review_document_count"] == 3
    assert family_configuration["review_unit_count"] == 2
    assert family_configuration["multi_document_family_count"] == 1
    assert family_configuration["context_only_member_count"] == 1
    assert family_configuration["relationship_exception_count"] == 0
    family_payload = stored_payloads["PRIVILEGE_FAMILY_CONTEXT"]
    assert family_payload["context_policy"] == {
        "context_only_members_are_in_review_denominator": False,
        "missing_relationships_remove_documents_from_review": False,
    }
    assert len(family_payload["families"]) == 2
    assert len(family_payload["documents"]) == 3

    repeated = client.post(
        f"/v1/matters/{matter['id']}/review-programs/{program['id']}/privilege-family-context",
        headers=auth(token),
        json={"expected_program_version_id": program["current_version"]["id"]},
    )
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["current_version"]["version"] == 2

    # Programs created before the Matter Definition phase was added retain
    # their pinned v1 history and upgrade through a new immutable version.
    with TestingSessionLocal() as db:
        stored_program = db.get(ReviewProgram, uuid.UUID(program["id"]))
        assert stored_program is not None
        stored_version = db.get(ReviewProgramVersion, stored_program.current_version_id)
        assert stored_version is not None
        stored_program.template_version = PRIVILEGE_REVIEW_V1.version
        stored_program.template_content_hash = PRIVILEGE_REVIEW_V1.content_hash
        stored_version.template_version = PRIVILEGE_REVIEW_V1.version
        stored_version.template_content_hash = PRIVILEGE_REVIEW_V1.content_hash
        legacy_configuration = dict(stored_version.configuration_snapshot)
        legacy_configuration["template_version"] = PRIVILEGE_REVIEW_V1.version
        stored_version.configuration_snapshot = legacy_configuration
        db.commit()

    start = client.post(
        f"/v1/matters/{matter['id']}/review-programs/{program['id']}/runs",
        headers=auth(token),
        json={"idempotency_key": "foundation-not-executable"},
    )
    assert start.status_code == 201, start.text
    run = start.json()
    assert run["status"] == "WAITING_FOR_USER"
    assert run["current_stage"] == "MATTER_DEFINITION"
    assert run["current_stage_ordinal"] == 3
    assert run["actions"][0]["action_type"] == "MATTER_DEFINITION_SETUP"
    upgraded = client.get(
        f"/v1/matters/{matter['id']}/review-programs/{program['id']}",
        headers=auth(token),
    )
    assert upgraded.status_code == 200, upgraded.text
    assert upgraded.json()["template_version"] == PRIVILEGE_REVIEW.version
    assert upgraded.json()["current_version"]["version"] == 3
    assert upgraded.json()["current_version"]["predecessor_version_id"] == program["current_version"]["id"]

    with TestingSessionLocal() as db:
        stored_program = db.get(ReviewProgram, uuid.UUID(program["id"]))
        stored_run = db.get(ReviewProgramRun, uuid.UUID(run["id"]))
        assert stored_program is not None and stored_run is not None
        evidence_reference = {"review_batch_run_id": str(uuid.uuid4()), "assessment_id": str(uuid.uuid4())}
        stored_run.progress_summary = {
            **stored_run.progress_summary,
            "privilege_evidence": evidence_reference,
            "privilege_adjudication_review_batch_run_id": str(uuid.uuid4()),
        }
        previous_action = db.get(ReviewProgramAction, stored_run.pending_action_id)
        assert previous_action is not None
        previous_action.status = "RESOLVED"
        _activate_stage_by_key(db, program=stored_program, run=stored_run, stage_key="PRIVILEGE_HUMAN_REVIEW")
        legacy_action = db.get(ReviewProgramAction, stored_run.pending_action_id)
        assert legacy_action is not None
        legacy_action.allowed_choices = [choice for choice in legacy_action.allowed_choices if choice["key"] == "STOP"]
        legacy_action_id = str(legacy_action.id)
        db.commit()

    run_url = f"/v1/matters/{matter['id']}/review-programs/{program['id']}/runs/{run['id']}"
    refreshed = client.get(run_url, headers=auth(token))
    assert refreshed.status_code == 200, refreshed.text
    action = next(action for action in refreshed.json()["actions"] if action["id"] == legacy_action_id)
    assert [choice["key"] for choice in action["allowed_choices"]] == ["REOPEN_ADJUDICATION", "STOP"]
    reopened = client.post(
        f"{run_url}/actions/{legacy_action_id}/resolve",
        headers=auth(token),
        json={"preview_hash": action["preview_hash"], "choice_key": "REOPEN_ADJUDICATION"},
    )
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["current_stage"] == "PRIVILEGE_ADJUDICATION"
    assert reopened.json()["status"] == "WAITING_FOR_USER"
    progress = reopened.json()["progress_summary"]
    assert progress["privilege_evidence"] == evidence_reference
    assert "privilege_adjudication_review_batch_run_id" not in progress


@pytest.mark.parametrize("has_search_index", [False, True])
def test_create_privilege_program_all_matter_creates_named_ready_batch(
    client: TestClient,
    root_token: str,
    monkeypatch,
    has_search_index: bool,
) -> None:
    created, _, matter, token = review_program_workspace(client, root_token)
    user_id = uuid.UUID(created["initial_admin"]["id"])
    document_ids = add_documents(matter["id"], user_id, count=4)
    with TestingSessionLocal() as db:
        target = db.scalar(
            select(MetadataDefinition).where(
                MetadataDefinition.matter_id == uuid.UUID(matter["id"]),
                MetadataDefinition.key == "privilege",
            )
        )
        assert target is not None
        target_id = target.id
        if has_search_index:
            db.add(SearchIndexGeneration(
                matter_id=uuid.UUID(matter["id"]), generation=1, index_name="matter-index-v1",
                alias_name="matter-index", schema_hash="a" * 64, schema_snapshot={},
                status="ACTIVE", document_count=len(document_ids),
            ))
            db.commit()

    settings = get_settings().model_copy(update={"dbos_enabled": True, "search_enabled": True})
    monkeypatch.setattr("app.privilege_review_programs.get_settings", lambda: settings)
    enqueued = []
    monkeypatch.setattr(
        "app.workflows.dispatcher.enqueue_review_batch",
        lambda _db, workflow_id, batch_id: enqueued.append((workflow_id, batch_id)),
    )

    def store_artifact(**kwargs):
        return (
            SimpleNamespace(
                artifact_id=uuid.uuid4(),
                content_hash=kwargs["content_hash"],
                byte_length=kwargs["byte_length"],
            ),
            True,
        )

    monkeypatch.setattr("app.privilege_review_programs.store_workflow_artifact", store_artifact)
    response = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(token),
        json={
            "template_key": "PRIVILEGE_REVIEW",
            "key": "whole-matter-privilege-review",
            "name": "Whole matter privilege review",
            "privilege_review": {
                "population_type": "ALL_MATTER",
                "review_batch_ids": [],
                "target_metadata_definition_id": str(target_id),
                "review_policy": "LLM_THEN_HUMAN",
                "keep_families_together": True,
            },
        },
    )
    assert response.status_code == 201, response.text
    program = response.json()
    population = program["current_version"]["configuration_snapshot"]["privilege_review"]["review_population"]
    assert population["selection_type"] == "ALL_MATTER"
    assert population["document_count"] == len(document_ids)
    assert population["created_all_matter_batch_id"] == population["review_batch_ids"][0]
    blocked_start = client.post(
        f"/v1/matters/{matter['id']}/review-programs/{program['id']}/runs",
        headers=auth(token),
        json={"idempotency_key": "requires-family-context"},
    )
    assert blocked_start.status_code == 409
    assert "prepare family context" in blocked_start.text

    with TestingSessionLocal() as db:
        batch = db.get(ReviewBatch, uuid.UUID(population["created_all_matter_batch_id"]))
        assert batch is not None
        assert batch.name == "Whole matter privilege review"
        assert batch.selection_type == "ALL_MATTER"
        assert batch.status == "READY"
        assert batch.search_status == ("QUEUED" if has_search_index else "NOT_CONFIGURED")
        assert enqueued == ([(f"{batch.workflow_id}:search", str(batch.id))] if has_search_index else [])
        assert batch.document_count == len(document_ids)
        assert (
            db.scalar(
                select(func.count()).select_from(ReviewBatchDocument).where(
                    ReviewBatchDocument.review_batch_id == batch.id
                )
            )
            == len(document_ids)
        )
        audit = db.scalar(
            select(AuditRecord).where(
                AuditRecord.action == "review_batch.created",
                AuditRecord.target_id == batch.id,
            )
        )
        assert audit is not None
        assert audit.details["review_program_id"] == program["id"]


def test_privilege_definition_acceptance_targets_family_evidence_packets() -> None:
    acceptance = next(stage for stage in PRIVILEGE_REVIEW.stages if stage.key == "DEFINITION_ACCEPTANCE")
    title, explanation, choices = _action_contract(PRIVILEGE_REVIEW, acceptance)
    assert title == "Accept the Matter Definition"
    assert "privilege evidence" in explanation
    assert choices[0]["label"] == "Accept for privilege review"

    evidence = next(stage for stage in PRIVILEGE_REVIEW.stages if stage.key == "PRIVILEGE_EVIDENCE")
    title, explanation, choices = _action_contract(PRIVILEGE_REVIEW, evidence)
    assert title == "Prepare family review packets"
    assert "missing-text" in explanation
    assert [choice["key"] for choice in choices] == ["PREPARE_EVIDENCE_PACKETS", "STOP"]

    ready_title, ready_explanation, ready_choices = _action_contract(
        PRIVILEGE_REVIEW,
        evidence,
        privilege_evidence_state="PACKETS_READY",
    )
    assert ready_title == "Start cited privilege-evidence extraction"
    assert "durable extraction workers" in ready_explanation
    assert [choice["key"] for choice in ready_choices] == ["START_EVIDENCE", "STOP"]

    adjudication = next(
        stage for stage in PRIVILEGE_REVIEW.stages if stage.key == "PRIVILEGE_ADJUDICATION"
    )
    adjudication_title, adjudication_explanation, adjudication_choices = _action_contract(
        PRIVILEGE_REVIEW,
        adjudication,
    )
    assert adjudication_title == "Run privilege recommendations"
    assert "stored as isolated coding results" in adjudication_explanation
    assert "Review Batch run" in adjudication_explanation
    assert "do not write the operational privilege field" in adjudication_explanation
    assert [choice["key"] for choice in adjudication_choices] == ["START_ADJUDICATION", "STOP"]

    human_review = next(
        stage for stage in PRIVILEGE_REVIEW.stages if stage.key == "PRIVILEGE_HUMAN_REVIEW"
    )
    human_title, human_explanation, human_choices = _action_contract(
        PRIVILEGE_REVIEW,
        human_review,
    )
    assert human_title == "Review privilege recommendations"
    assert "not enabled yet" in human_explanation
    assert [choice["key"] for choice in human_choices] == ["REOPEN_ADJUDICATION", "STOP"]


def test_latest_definition_assessment_reuses_frozen_accepted_provenance() -> None:
    matter_id = uuid.uuid4()
    revision_id = uuid.uuid4()
    assessment_id = uuid.uuid4()
    version_id = uuid.uuid4()
    content_hash = "a" * 64
    run = SimpleNamespace(id=uuid.uuid4(), matter_id=matter_id, current_program_version_id=version_id)
    version = SimpleNamespace(
        configuration_snapshot={
            "accepted_matter_definition": {
                "assessment_ids": [str(assessment_id)],
                "assessed_revision_id": str(revision_id),
                "content_hash": content_hash,
            }
        }
    )
    assessment = SimpleNamespace(
        id=assessment_id,
        matter_id=matter_id,
        matter_definition_revision_id=revision_id,
        definition_content_hash=content_hash,
        status="COMPLETED_WITH_ERRORS",
    )

    class FakeSession:
        @staticmethod
        def scalar(_query):
            return None

        @staticmethod
        def get(model, object_id):
            if model is ReviewProgramVersion and object_id == version_id:
                return version
            if model is MatterDefinitionAssessmentRun and object_id == assessment_id:
                return assessment
            return None

    child, resolved = _latest_definition_assessment(FakeSession(), run)

    assert child is None
    assert resolved is assessment


def test_whole_collection_scoring_completion_advances_to_coverage_gate(
    client: TestClient,
    root_token: str,
    root_admin,
) -> None:
    matter, model, snapshot, version_id, _ = approved_version_fixture(
        client,
        root_token,
        root_admin,
    )
    with TestingSessionLocal() as db:
        tenant = db.get(Tenant, uuid.UUID(model["tenant_id"]))
        assert tenant is not None
        tenant_slug = tenant.slug
    tenant_token = login(
        client,
        f"{tenant_slug}@example.com",
        "client-tenant-password-123",
    )
    tenant_user_id = uuid.UUID(client.get("/v1/auth/me", headers=auth(tenant_token)).json()["id"])
    create_response = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(tenant_token),
        json={"key": "scoring-projection", "name": "Scoring projection"},
    )
    assert create_response.status_code == 201, create_response.text
    program_id = uuid.UUID(create_response.json()["id"])
    runs_url = f"/v1/matters/{matter['id']}/review-programs/{program_id}/runs"
    start_response = client.post(
        runs_url,
        headers=auth(tenant_token),
        json={"idempotency_key": "scoring-projection"},
    )
    assert start_response.status_code == 201, start_response.text
    run_id = uuid.UUID(start_response.json()["id"])

    with TestingSessionLocal() as db:
        program = db.get(ReviewProgram, program_id)
        run = db.get(ReviewProgramRun, run_id)
        assert program is not None and run is not None
        initial_attempt = db.scalar(
            select(ReviewProgramStageAttempt).where(
                ReviewProgramStageAttempt.run_id == run.id,
                ReviewProgramStageAttempt.stage_key == "MATTER_DEFINITION",
            )
        )
        initial_action = db.scalar(
            select(ReviewProgramAction).where(
                ReviewProgramAction.run_id == run.id,
                ReviewProgramAction.status == "OPEN",
            )
        )
        assert initial_attempt is not None and initial_action is not None
        initial_attempt.status = "CANCELED"
        initial_attempt.completed_at = utcnow()
        initial_action.status = "CANCELED"
        initial_action.resolved_at = utcnow()
        run.pending_action_id = None
        attempt = _activate_stage_by_key(
            db,
            program=program,
            run=run,
            stage_key="WHOLE_COLLECTION_SCORING",
        )
        scoring_action = db.get(ReviewProgramAction, run.pending_action_id)
        assert scoring_action is not None
        scoring_action.status = "RESOLVED"
        scoring_action.resolved_by_user_id = tenant_user_id
        scoring_action.resolved_at = utcnow()
        run.pending_action_id = None
        run.status = "RUNNING"
        attempt.status = "RUNNING"

        prepared = prepare_scoring(
            db,
            matter_id=uuid.UUID(matter["id"]),
            classification_model_id=uuid.UUID(model["id"]),
            dataset_snapshot_id=snapshot.id,
            model_version_id=version_id,
        )
        scoring_run, created = create_scoring_run(
            db,
            prepared=prepared,
            idempotency_key="review-program-scoring-projection",
            actor_user_id=tenant_user_id,
            notification_parent_type="REVIEW_PROGRAM_RUN",
            notification_parent_id=run.id,
        )
        assert created is True
        link_review_program_child(
            db,
            program=program,
            run=run,
            stage_attempt=attempt,
            purpose="WHOLE_COLLECTION_SCORING",
            child_type="CLASSIFICATION_SCORING_RUN",
            child_id=scoring_run.id,
            derivation_key=f"whole-collection-scoring:{attempt.id}:{model['id']}",
            batching_policy="WHOLE_MATTER",
            context={"field_name": "Responsive"},
        )
        transition_job_execution(
            db,
            job_type=CLASSIFICATION_SCORING_RUN_JOB_TYPE,
            job_id=scoring_run.id,
            status="RUNNING",
            current_stage="SCORING_DOCUMENTS",
        )
        scoring_run.prediction_artifact_id = uuid.uuid4()
        scoring_run.prediction_content_hash = "a" * 64
        scoring_run.result_manifest_artifact_id = uuid.uuid4()
        scoring_run.result_manifest_content_hash = "b" * 64
        scoring_run.scored_document_count = scoring_run.population_document_count
        workflow = transition_job_execution(
            db,
            job_type=CLASSIFICATION_SCORING_RUN_JOB_TYPE,
            job_id=scoring_run.id,
            status="COMPLETED",
            current_stage="COMPLETED",
            progress_completed=scoring_run.progress_total,
        )
        project_review_program_classifier_scoring_terminal(
            db,
            scoring_run=scoring_run,
            workflow=workflow,
        )
        db.commit()

    read_response = client.get(f"{runs_url}/{run_id}", headers=auth(tenant_token))
    assert read_response.status_code == 200, read_response.text
    payload = read_response.json()
    assert payload["current_stage"] == "CLASSIFIER_POSITIVE_COVERAGE"
    assert payload["status"] == "WAITING_FOR_USER"
    scoring_summary = payload["progress_summary"]["whole_collection_scoring"]
    assert scoring_summary["state"] == "COMPLETED"
    assert scoring_summary["model_count"] == 1
    assert (
        scoring_summary["aggregate_model_document_counts"]["scored_document_count"]
        == (scoring_summary["aggregate_model_document_counts"]["population_document_count"])
    )
    coverage_action = next(action for action in payload["actions"] if action["status"] == "OPEN")
    assert coverage_action["stage_key"] == "CLASSIFIER_POSITIVE_COVERAGE"
    assert coverage_action["action_type"] == "CLASSIFIER_POSITIVE_COVERAGE"
    assert [choice["key"] for choice in coverage_action["allowed_choices"]] == [
        "RUN_COVERAGE",
        "STOP",
    ]
    assert coverage_action["decision_context"]["whole_collection_scoring"]["state"] == ("COMPLETED")
    coverage_plan = coverage_action["decision_context"]["coverage_plan"]
    assert coverage_plan["scope_type"] == "CLASSIFIER_POSITIVE_UNCOVERED"
    assert coverage_plan["batching_policy"] == "AD_HOC_BATCH"
    assert (
        coverage_plan["maximum_candidate_model_document_count"]
        == (scoring_summary["aggregate_model_document_counts"]["scored_document_count"])
    )


def test_classifier_positive_class_keys_respects_binary_positive_mapping() -> None:
    binary = SimpleNamespace(
        classification_strategy="BINARY",
        binary_mapping={"positive_class_key": "responsive"},
    )
    assert _classifier_positive_class_keys(binary, ["not-responsive"]) == []
    assert _classifier_positive_class_keys(binary, ["responsive", "responsive"]) == ["responsive"]

    one_vs_rest = SimpleNamespace(
        classification_strategy="ONE_VS_REST",
        binary_mapping=None,
    )
    assert _classifier_positive_class_keys(one_vs_rest, ["fraud", "delay", "fraud"]) == [
        "fraud",
        "delay",
    ]

    missing_mapping = SimpleNamespace(
        classification_strategy="BINARY",
        binary_mapping={},
    )
    with pytest.raises(ReviewProgramError, match="positive-class provenance"):
        _classifier_positive_class_keys(missing_mapping, ["responsive"])


def test_classifier_positive_coverage_minimum_confidence_validation() -> None:
    assert _classifier_positive_coverage_minimum_confidence(0.7) == 0.7
    assert _classifier_positive_coverage_minimum_confidence("0.85") == 0.85
    with pytest.raises(ReviewProgramError, match="number from 0 to 1"):
        _classifier_positive_coverage_minimum_confidence(1.01)
    with pytest.raises(ReviewProgramError, match="number from 0 to 1"):
        _classifier_positive_coverage_minimum_confidence(True)


def test_classifier_positive_coverage_failure_tolerance_uses_original_population() -> None:
    progress = {
        "classifier_positive_coverage": {
            "uncovered_document_count": 3,
            "coverage_population_document_count": 924,
        },
        "classifier_positive_coverage_attempts": [
            {"uncovered_document_count": 924},
        ],
    }

    population = _classifier_positive_coverage_population_count(progress)

    assert population == 924
    assert _classifier_positive_coverage_failure_is_tolerable(
        unresolved_document_count=3,
        population_document_count=population,
    )
    assert not _classifier_positive_coverage_failure_is_tolerable(
        unresolved_document_count=5,
        population_document_count=population,
    )
    assert not _classifier_positive_coverage_failure_is_tolerable(
        unresolved_document_count=1,
        population_document_count=200,
    )


def test_classifier_positive_coverage_reuses_complete_partial_coding_results() -> None:
    complete = SimpleNamespace(status="COMPLETED", coverage={}, source_content_hash="source-1")
    evidence_partial = SimpleNamespace(
        status="PARTIAL",
        source_content_hash="source-1",
        coverage={
            "input_complete": True,
            "question_complete": True,
            "evidence_complete": False,
        },
    )
    question_partial = SimpleNamespace(
        status="PARTIAL",
        source_content_hash="source-1",
        coverage={
            "input_complete": True,
            "question_complete": False,
            "evidence_complete": False,
        },
    )

    assert _is_usable_qa_coding_result(complete)
    assert _is_usable_qa_coding_result(evidence_partial)
    assert not _is_usable_qa_coding_result(question_partial)
    complete_profile_id = uuid.uuid4()
    evidence_partial_profile_id = uuid.uuid4()
    question_partial_profile_id = uuid.uuid4()
    current = _current_usable_qa_results(
        {
            complete_profile_id: complete,
            evidence_partial_profile_id: evidence_partial,
            question_partial_profile_id: question_partial,
        },
        expected_source_hash="source-1",
    )
    assert set(current) == {complete_profile_id, evidence_partial_profile_id}
    assert (
        _current_usable_qa_results(
            {complete_profile_id: complete},
            expected_source_hash="different-source",
        )
        == {}
    )


def test_classifier_training_definition_ids_use_frozen_target_selection() -> None:
    responsiveness_id = uuid.uuid4()
    privilege_id = uuid.uuid4()
    issue_tag_id = uuid.uuid4()
    run = SimpleNamespace(
        progress_summary={
            "accepted_qa_task": {
                "destination_metadata_definition_ids": [
                    str(responsiveness_id),
                    str(privilege_id),
                    str(issue_tag_id),
                ]
            }
        }
    )

    assert _classifier_training_definition_ids(
        run,
        training_labels={"classifier_metadata_definition_ids": [str(issue_tag_id)]},
    ) == [issue_tag_id]
    assert _classifier_training_definition_ids(
        run,
        training_labels={"selected_metadata_definition_ids": [str(issue_tag_id)]},
    ) == [issue_tag_id]
    assert _classifier_training_definition_ids(
        run,
        training_labels={},
    ) == [responsiveness_id, privilege_id, issue_tag_id]
    with pytest.raises(ReviewProgramError, match="Select at least one coding field"):
        _classifier_training_definition_ids(
            run,
            training_labels={},
            require_selection=True,
        )
    with pytest.raises(ReviewProgramError, match="outside the published Q&A task"):
        _classifier_training_definition_ids(
            run,
            training_labels={"classifier_metadata_definition_ids": [str(uuid.uuid4())]},
        )


def test_classifier_training_can_be_manually_retried_after_cause_is_corrected() -> None:
    assert _review_program_failure_allows_retry(
        SimpleNamespace(
            status="FAILED",
            current_stage="CLASSIFIER_TRAINING",
            failure_retriable=False,
        )
    )
    assert not _review_program_failure_allows_retry(
        SimpleNamespace(
            status="FAILED",
            current_stage="FINAL_ALIGNMENT",
            failure_retriable=False,
        )
    )


def test_classifier_positive_coverage_retry_archives_prior_batches(
    client: TestClient,
    root_token: str,
    root_admin,
) -> None:
    _, _, matter, token = review_program_workspace(client, root_token)
    program_response = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(token),
        json={"key": "coverage-retry-archive", "name": "Coverage retry archive"},
    )
    assert program_response.status_code == 201, program_response.text
    program_id = uuid.UUID(program_response.json()["id"])
    run_response = client.post(
        f"/v1/matters/{matter['id']}/review-programs/{program_id}/runs",
        headers=auth(token),
        json={"idempotency_key": "coverage-retry-archive-run"},
    )
    assert run_response.status_code == 201, run_response.text

    with TestingSessionLocal() as db:
        run = db.get(ReviewProgramRun, uuid.UUID(run_response.json()["id"]))
        assert run is not None
        attempt = db.scalar(select(ReviewProgramStageAttempt).where(ReviewProgramStageAttempt.run_id == run.id))
        assert attempt is not None
        batches = [
            ReviewBatch(
                matter_id=uuid.UUID(matter["id"]),
                name=f"Coverage attempt {ordinal}",
                selection_type="EXPLICIT_DOCUMENTS",
                selection_definition={"purpose": "CLASSIFIER_POSITIVE_QA_COVERAGE"},
                reviewer_value_visibility="OWN_VALUES",
                status="READY",
                search_status="NOT_CONFIGURED",
                workflow_id=f"test-coverage-retry:{uuid.uuid4()}",
                document_count=0,
                created_by_user_id=root_admin.id,
            )
            for ordinal in range(1, 3)
        ]
        db.add_all(batches)
        db.flush()
        db.add_all(
            ReviewProgramChild(
                run_id=run.id,
                stage_attempt_id=attempt.id,
                purpose="CLASSIFIER_POSITIVE_COVERAGE_BATCH",
                child_type="REVIEW_BATCH",
                child_id=batch.id,
                status="READY",
                derivation_key=f"coverage-retry-batch:{batch.id}",
                context={"batching_policy": "AD_HOC_BATCH"},
            )
            for batch in batches
        )
        db.flush()

        archived_ids = _archive_classifier_positive_coverage_children_for_retry(db, run=run)

        assert set(archived_ids) == {batch.id for batch in batches}
        assert all(batch.status == "ARCHIVED" for batch in batches)
        children = list(
            db.scalars(
                select(ReviewProgramChild).where(
                    ReviewProgramChild.run_id == run.id,
                    ReviewProgramChild.purpose == "CLASSIFIER_POSITIVE_COVERAGE_BATCH",
                )
            )
        )
        assert all(child.status == "ARCHIVED" for child in children)
        assert all(child.context["archive_reason"] == "CLASSIFIER_POSITIVE_COVERAGE_RETRY" for child in children)


def test_negative_population_qc_launch_retry_reuses_ready_batch(
    client: TestClient,
    root_token: str,
    root_admin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, matter, token = review_program_workspace(client, root_token)
    program_response = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(token),
        json={"key": "negative-qc-retry", "name": "Negative QC retry"},
    )
    assert program_response.status_code == 201, program_response.text
    run_response = client.post(
        f"/v1/matters/{matter['id']}/review-programs/{program_response.json()['id']}/runs",
        headers=auth(token),
        json={"idempotency_key": "negative-qc-retry-run"},
    )
    assert run_response.status_code == 201, run_response.text
    captured = {}
    monkeypatch.setattr(
        "app.review_programs.current_job_execution",
        lambda *args, **kwargs: SimpleNamespace(status="COMPLETED"),
    )
    monkeypatch.setattr(
        "app.review_programs.project_review_program_classifier_positive_coverage_batch_terminal",
        lambda db, *, batch, workflow: captured.update(batch=batch, workflow=workflow),
    )

    with TestingSessionLocal() as db:
        run = db.get(ReviewProgramRun, uuid.UUID(run_response.json()["id"]))
        program = db.get(ReviewProgram, uuid.UUID(program_response.json()["id"]))
        assert run is not None and program is not None
        attempt = db.scalar(select(ReviewProgramStageAttempt).where(ReviewProgramStageAttempt.run_id == run.id))
        assert attempt is not None
        run.status = "FAILED"
        run.current_stage = "NO_CODE_QC"
        run.current_stage_ordinal = 17
        run.failure_code = "NO_CODE_QC_LAUNCH_FAILED"
        run.failure_summary = "Legacy task rejected ad hoc execution"
        run.failure_retriable = True
        attempt.stage_key = "NO_CODE_QC"
        attempt.stage_ordinal = 17
        attempt.status = "FAILED"
        attempt.error_code = run.failure_code
        batch = ReviewBatch(
            matter_id=uuid.UUID(matter["id"]),
            name="Negative-population QC",
            selection_type="EXPLICIT_DOCUMENTS",
            selection_definition={"purpose": "NEGATIVE_POPULATION_QC"},
            reviewer_value_visibility="OWN_VALUES",
            status="READY",
            search_status="NOT_CONFIGURED",
            workflow_id=f"negative-qc-retry:{uuid.uuid4()}",
            document_count=0,
            created_by_user_id=root_admin.id,
        )
        db.add(batch)
        db.flush()
        db.add(
            ReviewProgramChild(
                run_id=run.id,
                stage_attempt_id=attempt.id,
                purpose="NEGATIVE_POPULATION_QC_BATCH",
                child_type="REVIEW_BATCH",
                child_id=batch.id,
                status="READY",
                derivation_key=f"negative-qc-retry:{attempt.id}",
                context={"batching_policy": "AD_HOC_BATCH"},
            )
        )
        db.flush()

        resumed = _resume_negative_population_qc_launch_failure(
            db,
            program=program,
            run=run,
        )

        assert resumed is True
        assert run.status == "RUNNING"
        assert run.failure_code is None
        assert attempt.status == "RUNNING"
        assert captured["batch"].id == batch.id


def test_classifier_positive_coverage_retry_reuses_approved_input(monkeypatch) -> None:
    action_id = uuid.uuid4()
    action = SimpleNamespace(
        id=action_id,
        status="OPEN",
        stage_key="CLASSIFIER_POSITIVE_COVERAGE",
        action_type="CLASSIFIER_POSITIVE_COVERAGE",
        preview_hash="preview-hash",
    )
    run = SimpleNamespace(
        current_stage="CLASSIFIER_POSITIVE_COVERAGE",
        status="WAITING_FOR_USER",
        pending_action_id=action_id,
        progress_summary={
            "classifier_positive_coverage_state": "RETRYING",
            "classifier_positive_coverage_attempts": [
                {"attempt": 1, "minimum_confidence": 0.7},
                {"attempt": 2, "minimum_confidence": 0.85},
            ],
        },
    )
    captured = {}

    def resolve_action(_db, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr("app.review_programs.resolve_review_program_action", resolve_action)
    db = SimpleNamespace(get=lambda model, identifier: action if identifier == action_id else None)

    resumed = _resume_classifier_positive_coverage_retry(
        db,
        program=SimpleNamespace(),
        run=run,
        actor=SimpleNamespace(),
    )

    assert resumed is True
    assert captured["choice_key"] == "RUN_COVERAGE"
    assert captured["input_payload"] == {"minimum_confidence": 0.85}
    assert _classifier_positive_coverage_retry_input({}) == {"minimum_confidence": 0.5}


def test_final_alignment_status_distinguishes_agreement_and_missing_coverage() -> None:
    responsive = {"responsive:true"}
    privilege = {"privilege:true"}

    assert _alignment_status(responsive, responsive, responsive) == "EXACT_ALL"
    assert _alignment_status(set(), responsive, responsive) == "QA_PAIR_EXACT"
    assert _alignment_status(responsive, responsive, privilege) == "PARTIAL"
    assert _alignment_status(responsive, privilege, set()) == "DISAGREEMENT"
    assert _alignment_status(responsive, responsive, None) == "INCOMPLETE"


def test_all_model_code_counts_resolve_missing_single_source_and_conflicts() -> None:
    documents = [uuid.uuid4() for _ in range(5)]
    left_run = uuid.uuid4()
    right_run = uuid.uuid4()
    definition = SimpleNamespace(
        type="ENUM",
        cardinality="SINGLE",
        allowed_values=[
            {"key": "not_privileged", "active": True},
            {"key": "privileged", "active": True},
            {"key": "retired", "active": False},
        ],
    )
    counts = _resolve_all_model_code_field_counts(
        document_ids=set(documents),
        source_claims={
            documents[0]: {left_run: {"privileged"}, right_run: {"privileged"}},
            documents[1]: {left_run: {"not_privileged"}},
            documents[2]: {left_run: {"privileged"}, right_run: {"not_privileged"}},
            documents[4]: {left_run: {"retired"}},
        },
        definition=definition,
    )

    assert counts == {
        "eligible_document_count": 2,
        "excluded_document_count": 3,
        "unlabeled_document_count": 1,
        "conflicting_document_count": 1,
        "invalid_document_count": 1,
        "positive_counts": {"privileged": 1, "not_privileged": 1},
    }


def test_all_model_code_preview_uses_resolved_run_counts(monkeypatch) -> None:
    definition_id = str(uuid.uuid4())
    monkeypatch.setattr(
        "app.review_programs._all_model_codes_count_preview",
        lambda *_args, **_kwargs: {
            definition_id: {
                "eligible_document_count": 1660,
                "excluded_document_count": 156,
                "unlabeled_document_count": 117,
                "conflicting_document_count": 39,
                "invalid_document_count": 0,
                "positive_counts": {
                    "needs_review": 38,
                    "not_privileged": 1455,
                    "privileged": 167,
                },
            }
        },
    )

    preview = _training_label_count_preview(
        None,  # type: ignore[arg-type]
        discovery_analysis={
            "fields": [
                {
                    "metadata_definition_id": definition_id,
                    "key": "privilege",
                    "display_name": "Privilege",
                    "exact_count": 1458,
                    "partial_count": 0,
                    "disagreement_count": 334,
                    "incomplete_count": 24,
                    "classes": [
                        {"value_key": "needs_review", "value_label": "Needs review", "exact_selected_count": 21},
                        {
                            "value_key": "not_privileged",
                            "value_label": "Not privileged",
                            "exact_selected_count": 1240,
                        },
                        {"value_key": "privileged", "value_label": "Privileged", "exact_selected_count": 81},
                    ],
                }
            ]
        },
        resolution={"policy": "ALL_MODEL_CODES", "profile_run_ids": [str(uuid.uuid4())]},
    )

    field = preview["fields"][0]
    assert field["eligible_document_count"] == 1660
    assert field["excluded_document_count"] == 156
    assert field["unlabeled_document_count"] == 117
    assert field["conflicting_document_count"] == 39
    assert field["basis"] == "All pinned model codings after excluding missing labels and conflicts"
    assert {value["value_key"]: value["positive_count"] for value in field["values"]} == {
        "needs_review": 38,
        "not_privileged": 1455,
        "privileged": 167,
    }


def test_final_alignment_source_status_separates_partial_from_source_mismatch() -> None:
    profile_id = uuid.uuid4()
    matching = SimpleNamespace(source_content_hash="current")
    mismatching = SimpleNamespace(source_content_hash="older")

    assert (
        _final_alignment_source_status(
            source_hash="current",
            document_results={profile_id: matching},
            current_results={profile_id: matching},
            required_profile_count=2,
        )
        == "PARTIAL_OR_MISSING_PROFILE"
    )
    assert (
        _final_alignment_source_status(
            source_hash="current",
            document_results={profile_id: mismatching},
            current_results={},
            required_profile_count=2,
        )
        == "SOURCE_VERSION_MISMATCH"
    )
    assert (
        _final_alignment_source_status(
            source_hash="current",
            document_results={},
            current_results={},
            required_profile_count=2,
        )
        == "MISSING_QA"
    )


def test_final_alignment_population_uses_selected_coverage_threshold() -> None:
    above = uuid.uuid4()
    at = uuid.uuid4()
    below = uuid.uuid4()
    negative = uuid.uuid4()
    unavailable = uuid.uuid4()

    assert _final_alignment_population_ids(
        {
            above: {"issues": {"issue:true"}, "maximum_probability": 0.91},
            at: {"issues": {"issue:true"}, "maximum_probability": 0.85},
            below: {"issues": {"issue:true"}, "maximum_probability": 0.849},
            negative: {"issues": set(), "maximum_probability": 0.99},
            unavailable: {"issues": {"issue:true"}, "maximum_probability": None},
        },
        minimum_confidence=0.85,
    ) == {above, at}


def test_final_alignment_recalculation_is_a_one_time_upgrade() -> None:
    historical_run = SimpleNamespace(progress_summary={"final_alignment": {"state": "COMPLETED"}})
    upgraded_run = SimpleNamespace(
        progress_summary={
            "final_alignment": {
                "state": "COMPLETED",
                "population_scope": "CLASSIFIER_POSITIVE_AT_OR_ABOVE_COVERAGE_THRESHOLD",
            }
        }
    )
    empty_run = SimpleNamespace(progress_summary={})

    assert _final_alignment_report_requires_recalculation(historical_run) is True
    assert _final_alignment_report_requires_recalculation(upgraded_run) is False
    assert _final_alignment_report_requires_recalculation(empty_run) is False


def test_final_alignment_codings_translate_frozen_keys_to_labels() -> None:
    codings = _alignment_codings(
        '["insurance_topics:reform","responsiveness:true"]',
        issue_labels={
            "insurance_topics:reform": "Insurance topics: Reform",
            "responsiveness:true": "Responsiveness: Yes",
        },
    )

    assert [item.model_dump() for item in codings] == [
        {"key": "insurance_topics:reform", "label": "Insurance topics: Reform"},
        {"key": "responsiveness:true", "label": "Responsiveness: Yes"},
    ]


def test_qa_population_statistics_extracts_selected_field_values() -> None:
    result = SimpleNamespace(
        recommendations={
            "reform": {
                "matched": True,
                "metadata_definition_key": "insurance_topics",
                "value": "reform",
                "confidence": 0.91,
            },
            "duplicate": {
                "matched": True,
                "metadata_definition_key": "insurance_topics",
                "value": "reform",
                "confidence": 0.87,
            },
            "other_field": {
                "matched": True,
                "metadata_definition_key": "privilege",
                "value": True,
            },
            "not_selected": {
                "matched": False,
                "metadata_definition_key": "insurance_topics",
                "value": "operations",
            },
        }
    )

    value_keys, values, confidence = _qa_result_field_values(result, "insurance_topics")

    assert value_keys == ("reform",)
    assert values == ("reform",)
    assert confidence == 0.91


def test_qa_population_statistics_adds_classifier_and_human_sources() -> None:
    document_id = uuid.uuid4()
    classifier = _classifier_population_source_value(
        {
            "statuses": ["SUCCESS"],
            "abstained": False,
            "issues": {"insurance_topics:reform", "privilege:true"},
            "maximum_candidate_probability": 0.93,
            "field_results": {
                "insurance_topics": {
                    "statuses": ["SUCCESS"],
                    "abstained": False,
                    "issues": {"reform"},
                    "maximum_candidate_probability": 0.93,
                },
                "privilege": {
                    "statuses": ["SUCCESS"],
                    "abstained": False,
                    "issues": {"true"},
                    "maximum_candidate_probability": 0.99,
                },
            },
        },
        "insurance_topics",
    )
    human = _human_population_source_value(
        {document_id: {"insurance_topics:operations", "privilege:false"}},
        document_id,
        "insurance_topics",
    )
    unavailable_human = _human_population_source_value({}, document_id, "insurance_topics")

    assert classifier.state == "EVALUATED"
    assert classifier.value_keys == ("reform",)
    assert classifier.top_confidence == 0.93
    assert human.state == "EVALUATED"
    assert human.value_keys == ("operations",)
    assert unavailable_human.state == "NOT_EVALUATED"


def test_negative_population_qc_gate_and_random_audit_interval() -> None:
    assert "NEGATIVE_POPULATION_QC_QA_PROFILE" in _QA_COVERAGE_PROFILE_PURPOSES
    stage = next(item for item in FIRST_PASS_REVIEW.stages if item.key == "NO_CODE_QC")
    title, explanation, choices = _action_contract(
        FIRST_PASS_REVIEW,
        stage,
        negative_qc_state="",
    )
    assert title == "Configure Negative-population QC"
    assert "calculated no-code populations" in explanation
    assert "Zero-count procedures cannot be launched" in explanation
    assert [choice["key"] for choice in choices] == ["START_QC", "STOP"]

    report_title, _, report_choices = _action_contract(
        FIRST_PASS_REVIEW,
        stage,
        negative_qc_state="REPORT_READY",
    )
    assert report_title == "Review Negative-population QC findings"
    assert [choice["key"] for choice in report_choices] == [
        "ACCEPT_QC",
        "REVIEW_QC_FINDINGS",
        "RETRIEVE_AND_RETRAIN",
        "REVISE_GUIDANCE",
        "STOP",
    ]
    review_title, _, review_choices = _action_contract(
        FIRST_PASS_REVIEW,
        stage,
        negative_qc_state="AWAITING_MANUAL_REVIEW",
    )
    assert review_title == "Complete the QC findings review"
    assert [choice["key"] for choice in review_choices] == ["CONFIRM_QC_REVIEW", "STOP"]

    completion = next(item for item in FIRST_PASS_REVIEW.stages if item.key == "COMPLETION")
    completion_title, completion_explanation, completion_choices = _action_contract(
        FIRST_PASS_REVIEW,
        completion,
    )
    assert completion_title == "Complete first-pass review"
    assert "does not publish" in completion_explanation
    assert [choice["key"] for choice in completion_choices] == ["COMPLETE", "STOP"]

    interval = _wilson_interval(5, 100)
    assert interval is not None
    assert interval[0] < 0.05 < interval[1]
    assert _wilson_interval(0, 0) is None
    assert _negative_population_qc_failure_is_tolerable(
        unresolved_document_count=1,
        population_document_count=300,
    )
    assert not _negative_population_qc_failure_is_tolerable(
        unresolved_document_count=2,
        population_document_count=300,
    )


def test_sufficient_issue_support_can_start_another_discovery_round() -> None:
    stage = next(item for item in FIRST_PASS_REVIEW.stages if item.key == "ISSUE_SUPPORT_DECISION")
    title, explanation, choices = _action_contract(
        FIRST_PASS_REVIEW,
        stage,
        support_state="SUFFICIENT",
    )

    assert title == "Review model alignment and issue support"
    assert "another discovery round" in explanation
    assert [choice["key"] for choice in choices] == ["CONTINUE", "SUPPLEMENT", "STOP"]
    supplement = next(choice for choice in choices if choice["key"] == "SUPPLEMENT")
    assert supplement["label"] == "Review more documents"
    assert "new document target and batch size" in supplement["consequence"]
    assert "previously reviewed" in supplement["consequence"]


def test_reconcile_refreshes_an_existing_sufficient_support_action() -> None:
    stage = next(item for item in FIRST_PASS_REVIEW.stages if item.key == "ISSUE_SUPPORT_DECISION")
    action_id = uuid.uuid4()
    action = SimpleNamespace(
        status="OPEN",
        stage_key="ISSUE_SUPPORT_DECISION",
        title="Review model alignment and issue support",
        explanation="Review the current support.",
        decision_context={"discovery_analysis": {"support_status": "SUFFICIENT"}},
        allowed_choices=[
            {"key": "CONTINUE", "label": "Accept current support", "consequence": "Continue."},
            {"key": "STOP", "label": "Stop program", "consequence": "Stop."},
        ],
        preview_hash="legacy-preview",
    )
    db = SimpleNamespace(get=lambda model, identifier: action if identifier == action_id else None)
    program = SimpleNamespace(
        template_key=FIRST_PASS_REVIEW.key,
        template_version=FIRST_PASS_REVIEW.version,
        template_content_hash=FIRST_PASS_REVIEW.content_hash,
    )
    run = SimpleNamespace(
        status="WAITING_FOR_USER",
        current_stage="ISSUE_SUPPORT_DECISION",
        current_stage_ordinal=stage.ordinal,
        pending_action_id=action_id,
        progress_summary={"discovery_analysis": {"support_status": "SUFFICIENT"}},
    )

    assert _refresh_issue_support_action_contract(db, program=program, run=run) is True
    assert [choice["key"] for choice in action.allowed_choices] == [
        "CONTINUE",
        "SUPPLEMENT",
        "STOP",
    ]
    assert action.preview_hash != "legacy-preview"
    assert _refresh_issue_support_action_contract(db, program=program, run=run) is False


def test_superseded_negative_population_qc_inventory_work_is_a_no_op(
    client: TestClient,
    root_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, matter, token = review_program_workspace(client, root_token)
    created = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(token),
        json={"key": "stale-negative-qc", "name": "Stale negative QC"},
    )
    assert created.status_code == 201, created.text
    started = client.post(
        f"/v1/matters/{matter['id']}/review-programs/{created.json()['id']}/runs",
        headers=auth(token),
        json={"idempotency_key": "stale-negative-qc"},
    )
    assert started.status_code == 201, started.text
    run_id = uuid.UUID(started.json()["id"])
    with TestingSessionLocal() as db:
        attempt = db.scalar(select(ReviewProgramStageAttempt).where(ReviewProgramStageAttempt.run_id == run_id))
        assert attempt is not None
        attempt_id = attempt.id

    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    materialize_review_program_negative_population_qc_inventory(run_id, attempt_id)


def test_negative_population_qc_setup_requires_explicit_selected_procedures() -> None:
    payload = ReviewProgramNegativePopulationQCSetup.model_validate(
        {
            "preview_hash": "a" * 64,
            "inventory_content_hash": "b" * 64,
            "selected_procedures": ["RANDOM_AUDIT"],
            "random_sample_size": 200,
            "near_threshold_sample_size": 0,
            "cohort_control_sample_size": 0,
            "mandatory_review_limit": 0,
        }
    )
    assert payload.selected_procedures == ["RANDOM_AUDIT"]

    with pytest.raises(ValueError, match="requires a sample size"):
        ReviewProgramNegativePopulationQCSetup.model_validate(
            {
                "preview_hash": "a" * 64,
                "inventory_content_hash": "b" * 64,
                "selected_procedures": ["NEAR_THRESHOLD"],
                "random_sample_size": 0,
                "near_threshold_sample_size": 0,
                "cohort_control_sample_size": 0,
                "mandatory_review_limit": 0,
            }
        )


def test_negative_population_qc_record_types_require_record_type_control() -> None:
    with pytest.raises(ValueError, match="Record types may be selected only"):
        ReviewProgramNegativePopulationQCSetup.model_validate(
            {
                "preview_hash": "a" * 64,
                "inventory_content_hash": "b" * 64,
                "selected_procedures": ["RANDOM_AUDIT"],
                "selected_record_types": ["EMAIL"],
                "random_sample_size": 1,
                "near_threshold_sample_size": 0,
                "cohort_control_sample_size": 0,
                "mandatory_review_limit": 0,
            }
        )


def test_completion_freezes_report_and_closes_run(
    client: TestClient,
    root_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, matter, token = review_program_workspace(client, root_token)
    created = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(token),
        json={"key": "completion-proof", "name": "Completion proof"},
    )
    assert created.status_code == 201, created.text
    program_id = created.json()["id"]
    started = client.post(
        f"/v1/matters/{matter['id']}/review-programs/{program_id}/runs",
        headers=auth(token),
        json={"idempotency_key": "completion-proof"},
    )
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    with TestingSessionLocal() as db:
        program = db.get(ReviewProgram, uuid.UUID(program_id))
        run = db.get(ReviewProgramRun, uuid.UUID(run_id))
        assert program is not None and run is not None
        old_action = db.get(ReviewProgramAction, run.pending_action_id)
        assert old_action is not None
        old_action.status = "SUPERSEDED"
        old_attempt = db.get(ReviewProgramStageAttempt, old_action.stage_attempt_id)
        assert old_attempt is not None
        old_attempt.status = "CANCELED"
        old_attempt.completed_at = utcnow()
        run.pending_action_id = None
        run.progress_summary = {
            **run.progress_summary,
            "accepted_matter_definition": {"revision": 1},
            "accepted_qa_task": {"task_version_id": str(uuid.uuid4())},
            "training_labels": {"state": "FROZEN"},
            "classifier_results": {"state": "ACCEPTED"},
            "whole_collection_scoring": {"state": "COMPLETED", "models": []},
            "classifier_positive_coverage": {"state": "COMPLETED"},
            "final_alignment": {"state": "COMPLETED", "alignment_counts": {}},
            "negative_population_qc": {
                "state": "REPORT_READY",
                "report": {
                    "state": "COMPLETED",
                    "unresolved_document_count": 2,
                    "mandatory_unreviewable_count": 1,
                    "limitations": ["Synthetic limitation"],
                },
            },
            "negative_population_qc_state": "ACCEPTED",
        }
        _activate_stage_by_key(db, program=program, run=run, stage_key="COMPLETION")
        completion_action = db.get(ReviewProgramAction, run.pending_action_id)
        assert completion_action is not None
        preview_hash = completion_action.preview_hash
        action_id = completion_action.id
        db.commit()

    artifact_id = uuid.uuid4()
    monkeypatch.setattr(
        "app.review_programs.store_workflow_artifact",
        lambda **kwargs: (
            SimpleNamespace(artifact_id=artifact_id, content_hash=kwargs["content_hash"]),
            True,
        ),
    )
    completed = client.post(
        f"/v1/matters/{matter['id']}/review-programs/{program_id}/runs/{run_id}/actions/{action_id}/resolve",
        headers=auth(token),
        json={
            "preview_hash": preview_hash,
            "choice_key": "COMPLETE",
            "reason": "Senior attorney accepted the documented limitations.",
        },
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "COMPLETED"
    summary = completed.json()["progress_summary"]["completion_report"]
    assert summary["artifact_id"] == str(artifact_id)
    assert summary["publication_effect"] == "NONE"
    assert summary["unresolved"] == {
        "final_alignment_incomplete_count": 0,
        "qc_unresolved_document_count": 2,
        "manual_resolution_document_count": 1,
    }

    report = client.get(
        f"/v1/matters/{matter['id']}/review-programs/{program_id}/runs/{run_id}/completion",
        headers=auth(token),
    )
    assert report.status_code == 200, report.text
    assert report.json()["artifact_id"] == str(artifact_id)
    assert report.json()["completion_reason"] == "Senior attorney accepted the documented limitations."
    assert report.json()["report"]["completion"]["publication_effect"] == "NONE"


def test_starting_replacement_run_requires_confirmation_for_failed_current_run(
    client: TestClient,
    root_token: str,
) -> None:
    _, _, matter, token = review_program_workspace(client, root_token)
    create_response = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(token),
        json={"key": "replacement-guard", "name": "Replacement guard"},
    )
    assert create_response.status_code == 201, create_response.text
    program_id = create_response.json()["id"]
    runs_url = f"/v1/matters/{matter['id']}/review-programs/{program_id}/runs"
    started = client.post(
        runs_url,
        headers=auth(token),
        json={"idempotency_key": "original-run"},
    )
    assert started.status_code == 201, started.text

    with TestingSessionLocal() as db:
        run = db.get(ReviewProgramRun, uuid.UUID(started.json()["id"]))
        assert run is not None
        run.status = "FAILED"
        run.failure_retriable = True
        run.failure_summary = "Temporary infrastructure failure"
        db.commit()

    blocked = client.post(
        runs_url,
        headers=auth(token),
        json={"idempotency_key": "replacement-run"},
    )
    assert blocked.status_code == 409, blocked.text
    assert "unfinished failed run" in blocked.json()["error"]["message"]

    replacement = client.post(
        runs_url,
        headers=auth(token),
        json={
            "idempotency_key": "replacement-run",
            "confirm_replace_unfinished_run": True,
        },
    )
    assert replacement.status_code == 201, replacement.text
    assert replacement.json()["id"] != started.json()["id"]

    with TestingSessionLocal() as db:
        program = db.get(ReviewProgram, uuid.UUID(program_id))
        original = db.get(ReviewProgramRun, uuid.UUID(started.json()["id"]))
        assert program is not None and original is not None
        assert program.current_run_id == uuid.UUID(replacement.json()["id"])
        assert original.status == "FAILED"


def test_synthetic_run_advances_waits_resumes_retries_reconciles_and_cancels(
    client: TestClient,
    root_token: str,
    root_admin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.analysis_task_batch.get_settings",
        lambda: SimpleNamespace(openai_api_key="test-openai-api-key"),
    )
    _, _, matter, token = review_program_workspace(client, root_token)
    enable_definition_assessments(matter["id"], root_admin)
    create_response = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(token),
        json={"key": "coordinator-proof", "name": "Coordinator proof"},
    )
    assert create_response.status_code == 201, create_response.text
    program_id = create_response.json()["id"]
    runs_url = f"/v1/matters/{matter['id']}/review-programs/{program_id}/runs"

    first_start = client.post(
        runs_url,
        headers=auth(token),
        json={"idempotency_key": "coordinator-proof-run"},
    )
    assert first_start.status_code == 201, first_start.text
    run_id = first_start.json()["id"]
    assert first_start.json()["status"] == "WAITING_FOR_USER"
    assert first_start.json()["current_stage"] == "MATTER_DEFINITION"
    assert len(first_start.json()["stage_attempts"]) == 1

    repeated_start = client.post(
        runs_url,
        headers=auth(token),
        json={"idempotency_key": "coordinator-proof-run"},
    )
    assert repeated_start.status_code == 201, repeated_start.text
    assert repeated_start.json()["id"] == run_id
    competing_start = client.post(
        runs_url,
        headers=auth(token),
        json={
            "idempotency_key": "different-run",
            "confirm_replace_unfinished_run": True,
        },
    )
    assert competing_start.status_code == 409

    with TestingSessionLocal() as db:
        program = db.get(ReviewProgram, uuid.UUID(program_id))
        run = db.get(ReviewProgramRun, uuid.UUID(run_id))
        assert program is not None and run is not None
        first_attempt = db.scalar(select(ReviewProgramStageAttempt).where(ReviewProgramStageAttempt.run_id == run.id))
        assert first_attempt is not None
        with pytest.raises(ReviewProgramError, match="requires NONE batching"):
            link_review_program_child(
                db,
                program=program,
                run=run,
                stage_attempt=first_attempt,
                purpose="synthetic",
                child_type="synthetic_job",
                child_id=uuid.uuid4(),
                derivation_key="invalid-batching",
                batching_policy="AD_HOC_BATCH",
            )

    waiting = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert waiting.status_code == 200, waiting.text
    setup_action = next(action for action in waiting.json()["actions"] if action["status"] == "OPEN")
    assert setup_action["action_type"] == "MATTER_DEFINITION_SETUP"
    assert {choice["key"] for choice in setup_action["allowed_choices"]} == {
        "CREATE",
        "CLONE",
        "ADOPT",
        "STOP",
    }
    counts = client.get("/v1/notifications/counts", headers=auth(token))
    assert counts.status_code == 200
    assert counts.json()["action_required"] == 1

    setup = client.post(
        f"{runs_url}/{run_id}/actions/{setup_action['id']}/definition-setup",
        headers=auth(token),
        json={
            "preview_hash": setup_action["preview_hash"],
            "mode": "CREATE",
            "definition_key": "coordinator-proof-definition",
            "name": "Coordinator proof definition",
            "content_markdown": "# Review instructions\n\nIssue 1: hurricane insurance disruption.",
            "assessment_target_document_count": 10,
        },
    )
    assert setup.status_code == 200, setup.text
    assert setup.json()["current_stage"] == "DEFINITION_ASSESSMENT"
    assert setup.json()["status"] == "RUNNING"

    with TestingSessionLocal() as db:
        setup_notification = db.scalar(
            select(Notification).where(
                Notification.source_type == "review_program_action",
                Notification.source_id == uuid.UUID(setup_action["id"]),
            )
        )
        assert setup_notification is not None
        assert setup_notification.resolution_code == "CREATE"
        assert setup_notification.resolved_at is not None
        child = db.scalar(
            select(ReviewProgramChild).where(
                ReviewProgramChild.run_id == uuid.UUID(run_id),
                ReviewProgramChild.child_type == "MATTER_DEFINITION_ASSESSMENT",
            )
        )
        assert child is not None
        assert child.context["batching_policy"] == "AD_HOC_BATCH"
        first_assessment = db.get(MatterDefinitionAssessmentRun, child.child_id)
        assert first_assessment is not None
        assert first_assessment.execution_mode == "EVIDENCE_FIRST_V1"
        workflow_run = db.get(WorkflowRun, first_assessment.workflow_run_id)
        assert workflow_run is not None
        assert workflow_run.notification_policy == "PARENT_MANAGED"
        assert workflow_run.notification_parent_type == "REVIEW_PROGRAM_RUN"
        assert workflow_run.notification_parent_id == uuid.UUID(run_id)
        monkeypatch.setattr(
            "app.assessment_workflow_reconciliation.get_dbos_client",
            lambda: SimpleNamespace(
                list_workflows=lambda **_: [
                    SimpleNamespace(
                        workflow_id=workflow_run.dbos_workflow_id,
                        status="ERROR",
                        error="Synthetic durable assessment failure",
                    )
                ]
            ),
        )
    enabled_settings = get_settings().model_copy(update={"dbos_enabled": True})
    app.dependency_overrides[get_settings] = lambda: enabled_settings
    try:
        failed = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    finally:
        app.dependency_overrides.pop(get_settings, None)
    assert failed.status_code == 200
    assert failed.json()["status"] == "FAILED"
    assert failed.json()["failure_retriable"] is True
    with TestingSessionLocal() as db:
        assessment = db.get(MatterDefinitionAssessmentRun, first_assessment.id)
        workflow = db.get(WorkflowRun, workflow_run.id)
        assert assessment is not None and workflow is not None
        assert assessment.status == "FAILED"
        assert workflow.status == "FAILED"
        assert assessment.error_message == "Synthetic durable assessment failure"
    retried = client.post(
        f"{runs_url}/{run_id}/retry",
        headers=auth(token),
        json={"idempotency_key": "retry-definition-assessment"},
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "RUNNING"
    assert retried.json()["current_stage"] == "DEFINITION_ASSESSMENT"
    assert retried.json()["stage_attempts"][-1]["attempt"] == 2

    with TestingSessionLocal() as db:
        children = list(
            db.scalars(
                select(ReviewProgramChild)
                .where(
                    ReviewProgramChild.run_id == uuid.UUID(run_id),
                    ReviewProgramChild.child_type == "MATTER_DEFINITION_ASSESSMENT",
                )
                .order_by(ReviewProgramChild.created_at, ReviewProgramChild.id)
            )
        )
        assert len(children) == 2
        assessment = db.get(MatterDefinitionAssessmentRun, children[-1].child_id)
        assert assessment is not None
        assessment.status = "COMPLETED"
        assessment.completed_at = utcnow()
        assessment.synthesis_result = {"status": "SUFFICIENT"}
        db.add(
            MatterDefinitionAssessmentQuery(
                assessment_run_id=assessment.id,
                ordinal=1,
                criterion_key="hurricane-disruption",
                criterion_label="Hurricane disruption",
                rationale="Identify responsive insurance disruption documents.",
                search_request={"query": "hurricane disruption"},
                quota=10,
                result_count=5,
            )
        )
        db.add(
            MatterDefinitionAssessmentQuestion(
                assessment_run_id=assessment.id,
                question="Should hurricane preparation communications be responsive?",
                rationale="The definition does not distinguish preparation from response.",
                priority="HIGH",
                blocking=True,
            )
        )
        db.commit()

    reconciled_assessment = client.post(f"{runs_url}/{run_id}/reconcile", headers=auth(token))
    assert reconciled_assessment.status_code == 200, reconciled_assessment.text
    assert reconciled_assessment.json()["current_stage"] == "DEFINITION_REFINEMENT"
    assert reconciled_assessment.json()["status"] == "WAITING_FOR_USER"
    with TestingSessionLocal() as db:
        assessment = db.get(
            MatterDefinitionAssessmentRun,
            uuid.UUID(reconciled_assessment.json()["progress_summary"]["current_assessment_id"]),
        )
        assert assessment is not None
        assessment.status = "QUEUED"
        assessment.synthesis_result = None
        db.commit()
    live_retry = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert live_retry.status_code == 200, live_retry.text
    live_action = next(action for action in live_retry.json()["actions"] if action["status"] == "OPEN")
    assert live_action["decision_context"]["assessment"]["status"] == "QUEUED"
    with TestingSessionLocal() as db:
        assessment = db.get(
            MatterDefinitionAssessmentRun,
            uuid.UUID(reconciled_assessment.json()["progress_summary"]["current_assessment_id"]),
        )
        assert assessment is not None
        assessment.status = "COMPLETED"
        assessment.synthesis_result = {"status": "SUFFICIENT"}
        db.commit()
    refinement_action = next(action for action in reconciled_assessment.json()["actions"] if action["status"] == "OPEN")
    assert refinement_action["title"] == "Resolve findings and publish the revised Matter Definition"
    assert (
        next(choice["label"] for choice in refinement_action["allowed_choices"] if choice["key"] == "CONTINUE")
        == "Continue after publication"
    )
    assert refinement_action["decision_context"]["assessment"]["publication_required"] is False
    assert refinement_action["decision_context"]["assessment"]["publication_ready"] is True
    blocked = client.post(
        f"{runs_url}/{run_id}/actions/{refinement_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": refinement_action["preview_hash"],
            "choice_key": "CONTINUE",
        },
    )
    assert blocked.status_code == 409
    assert "blocking assessment question" in blocked.text
    with TestingSessionLocal() as db:
        question = db.scalar(
            select(MatterDefinitionAssessmentQuestion).where(
                MatterDefinitionAssessmentQuestion.assessment_run_id
                == uuid.UUID(reconciled_assessment.json()["progress_summary"]["current_assessment_id"])
            )
        )
        assert question is not None
        question.status = "DISMISSED"
        db.commit()
    refined = client.post(
        f"{runs_url}/{run_id}/actions/{refinement_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": refinement_action["preview_hash"],
            "choice_key": "CONTINUE",
        },
    )
    assert refined.status_code == 200, refined.text
    assert refined.json()["current_stage"] == "DEFINITION_ACCEPTANCE"
    assert refined.json()["status"] == "WAITING_FOR_USER"
    acceptance_action = next(action for action in refined.json()["actions"] if action["status"] == "OPEN")
    assert {choice["key"] for choice in acceptance_action["allowed_choices"]} == {
        "ACCEPT",
        "REASSESS",
        "STOP",
    }
    reassessed = client.post(
        f"{runs_url}/{run_id}/actions/{acceptance_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": acceptance_action["preview_hash"],
            "choice_key": "REASSESS",
        },
    )
    assert reassessed.status_code == 200, reassessed.text
    assert reassessed.json()["current_stage"] == "DEFINITION_ASSESSMENT"
    assert reassessed.json()["progress_summary"]["definition_assessment_round"] == 2
    with TestingSessionLocal() as db:
        assessment = db.get(
            MatterDefinitionAssessmentRun,
            uuid.UUID(reassessed.json()["progress_summary"]["current_assessment_id"]),
        )
        assert assessment is not None
        assessment.status = "COMPLETED"
        assessment.completed_at = utcnow()
        assessment.synthesis_result = {"status": "SUFFICIENT"}
        db.add(
            MatterDefinitionAssessmentQuery(
                assessment_run_id=assessment.id,
                ordinal=1,
                criterion_key="hurricane-disruption",
                criterion_label="Hurricane disruption",
                rationale="Identify responsive insurance disruption documents.",
                search_request={"query": "hurricane disruption"},
                quota=10,
                result_count=6,
            )
        )
        db.add(
            MatterDefinitionAssessmentQuestion(
                assessment_run_id=assessment.id,
                question="Should the final refinement include indirect hurricane claims?",
                rationale="The final assessment identified one remaining boundary.",
                priority="HIGH",
                blocking=True,
                status="ANSWERED",
                answer="Include indirect hurricane claims.",
            )
        )
        program = db.get(ReviewProgram, uuid.UUID(program_id))
        definition = db.get(MatterDefinition, program.matter_definition_id if program else None)
        matter_record = db.get(Matter, uuid.UUID(matter["id"]))
        assert program is not None and definition is not None and matter_record is not None
        version = db.get(ReviewProgramVersion, program.current_version_id)
        assert version is not None
        configuration = dict(version.configuration_snapshot)
        configuration["matter_definition_policy"] = {
            **dict(configuration.get("matter_definition_policy") or {}),
            "maximum_assessment_rounds": 2,
        }
        version.configuration_snapshot = configuration
        _, refined_revision = append_matter_definition_revision(
            db,
            matter=matter_record,
            matter_definition_id=definition.id,
            actor_user_id=root_admin.id,
            content_markdown="# Refined Matter Definition\n\nInclude indirect hurricane claims.",
            source_kind="ASSESSMENT_REFINEMENT",
            based_on_revision=definition.current_revision,
        )
        definition.published_revision = refined_revision.revision
        assessment.guidance_refinement_status = "COMPLETED"
        assessment.refined_matter_definition_revision_id = refined_revision.id
        db.commit()
    third_result = client.post(f"{runs_url}/{run_id}/reconcile", headers=auth(token))
    assert third_result.status_code == 200, third_result.text
    third_refinement = next(action for action in third_result.json()["actions"] if action["status"] == "OPEN")
    assert third_refinement["decision_context"]["assessment"]["assessment_round_limit_reached"] is True
    third_ready = client.post(
        f"{runs_url}/{run_id}/actions/{third_refinement['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": third_refinement["preview_hash"],
            "choice_key": "CONTINUE",
            "input": {"final_round_decision": "ACCEPT_REFINEMENT"},
        },
    )
    assert third_ready.status_code == 200, third_ready.text
    assert third_ready.json()["current_stage"] == "QA_TASK_SETUP"
    assert third_ready.json()["status"] == "WAITING_FOR_USER"
    frozen = third_ready.json()["progress_summary"]["accepted_matter_definition"]
    assert frozen["issue_keys"] == ["hurricane-disruption"]
    assert len(frozen["assessment_ids"]) == 3
    assert frozen["assessment_status"] == "FINAL_REFINEMENT_ACCEPTED_WITHOUT_REASSESSMENT"
    acceptance_attempt = next(
        attempt for attempt in third_ready.json()["stage_attempts"] if attempt["stage_key"] == "DEFINITION_ACCEPTANCE"
    )
    assert acceptance_attempt["status"] == "COMPLETED"

    qa_action = next(action for action in third_ready.json()["actions"] if action["status"] == "OPEN")
    with TestingSessionLocal() as db:
        destination = MetadataDefinition(
            matter_id=uuid.UUID(matter["id"]),
            key="responsive",
            display_name="Responsive",
            type="BOOLEAN",
            cardinality="SINGLE",
            value_source="ASSERTED",
            assertion_policy="IMMEDIATE",
            resolution_policy="EXPLICIT_ONLY",
            searchable=True,
            facetable=True,
            normalize_to_lowercase=False,
            reviewable=True,
            ai_assignable=True,
            status="ACTIVE",
        )
        db.add(destination)
        db.commit()
        destination_id = destination.id
    generated = client.post(
        f"{runs_url}/{run_id}/actions/{qa_action['id']}/qa-setup",
        headers=auth(token),
        json={
            "preview_hash": qa_action["preview_hash"],
            "task_key": "coordinator_qa",
            "name": "Coordinator Q&A",
            "destination_metadata_definition_ids": [str(destination_id)],
        },
    )
    assert generated.status_code == 202, generated.text
    assert generated.json()["progress_summary"]["qa_task_setup_state"] == "COMPILING"
    setup = generated.json()["progress_summary"]["qa_task_setup"]
    with TestingSessionLocal() as db:
        task_version = db.get(MatterAnalysisTaskVersion, uuid.UUID(setup["task_version_id"]))
        workflow = db.get(WorkflowRun, uuid.UUID(setup["compiler_workflow_run_id"]))
        assert task_version is not None and workflow is not None
        assert task_version.scope_policy == {
            "allowed_modes": ["PARTITIONED_SET", "AD_HOC_BATCH"],
            "default_mode": "PARTITIONED_SET",
        }
        task_version.compilation_status = "READY"
        task_version.decision_specification = {}
        task_version.specification_content_hash = "b" * 64
        task_version.validation_report = {"status": "VALID", "errors": [], "warnings": []}
        workflow.status = "COMPLETED"
        workflow.completed_at = utcnow()
        project_review_program_qa_compilation_terminal(db, workflow=workflow)
        db.commit()
    publication_state = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert publication_state.status_code == 200, publication_state.text
    publication_action = next(action for action in publication_state.json()["actions"] if action["status"] == "OPEN")
    assert publication_action["action_type"] == "QA_TASK_PUBLICATION"
    resumed = client.post(
        f"{runs_url}/{run_id}/actions/{publication_action['id']}/resolve",
        headers=auth(token),
        json={"preview_hash": publication_action["preview_hash"], "choice_key": "PUBLISH"},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "WAITING_FOR_USER"
    assert resumed.json()["current_stage"] == "DISCOVERY_QA"
    discovery_action = next(action for action in resumed.json()["actions"] if action["status"] == "OPEN")
    assert discovery_action["action_type"] == "DISCOVERY_QA_SETUP"
    user_id = uuid.UUID(client.get("/v1/auth/me", headers=auth(token)).json()["id"])
    document_ids = [uuid.UUID(value) for value in add_documents(matter["id"], user_id, count=3)]
    with TestingSessionLocal() as db:
        diagnostic_batch = ReviewBatch(
            matter_id=uuid.UUID(matter["id"]),
            name="Accepted assessment diagnostic batch",
            selection_type="EXPLICIT_DOCUMENTS",
            selection_definition={"type": "EXPLICIT_DOCUMENTS"},
            reviewer_value_visibility="OWN_VALUES",
            status="READY",
            search_status="NOT_CONFIGURED",
            workflow_id=f"test-diagnostic-batch:{uuid.uuid4()}",
            document_count=1,
            created_by_user_id=user_id,
        )
        db.add(diagnostic_batch)
        db.flush()
        db.add(
            ReviewBatchDocument(
                review_batch_id=diagnostic_batch.id,
                matter_document_id=document_ids[0],
                sequence_number=1,
            )
        )
        run = db.get(ReviewProgramRun, uuid.UUID(run_id))
        assert run is not None
        progress = dict(run.progress_summary or {})
        accepted_definition = dict(progress["accepted_matter_definition"])
        accepted_definition["diagnostic_batch_ids"] = [str(diagnostic_batch.id)]
        progress["accepted_matter_definition"] = accepted_definition
        run.progress_summary = progress
        db.commit()
    search_hits = list(document_ids)
    search_requests: list[dict] = []

    def fake_search_document_ids(*args, **kwargs):
        search_requests.append(kwargs)
        return list(search_hits)

    monkeypatch.setattr(batch_sets, "search_document_ids", fake_search_document_ids)

    published_populations: list[list[uuid.UUID]] = []
    manifest_populations: dict[uuid.UUID, list[uuid.UUID]] = {}

    def publish_manifest(db, *, prepared, **kwargs):
        population = prepared_manifest_document_ids(prepared)
        published_populations.append(population)
        manifest_id = uuid.uuid4()
        manifest_populations[manifest_id] = population
        manifest = AnalysisInputManifest(
            id=manifest_id,
            tenant_id=kwargs["tenant_id"],
            client_id=kwargs["client_id"],
            matter_id=kwargs["matter_id"],
            owner_type=kwargs["owner_type"],
            owner_id=kwargs["owner_id"],
            scope_type=prepared.scope_type,
            scope_id=prepared.scope_id,
            manifest_schema="analysis-input-manifest",
            manifest_schema_version=1,
            resolver_version=prepared.contract.resolver_version,
            input_contract=prepared.contract.model_dump(mode="json"),
            input_contract_hash=prepared.contract_hash,
            derivation_key=prepared.content_hash,
            artifact_id=uuid.uuid4(),
            artifact_content_hash=prepared.content_hash,
            artifact_byte_length=prepared.byte_length,
            item_count=prepared.item_count,
            manifest_status="FINALIZED",
            producer_kind=kwargs["producer_kind"],
            producer_run_id=kwargs["producer_run_id"],
            created_by_user_id=kwargs["actor_user_id"],
            finalized_at=utcnow(),
        )
        db.add(manifest)
        db.flush()
        return manifest, object()

    monkeypatch.setattr("app.review_programs.publish_analysis_input_manifest", publish_manifest)
    discovery_started = client.post(
        f"{runs_url}/{run_id}/actions/{discovery_action['id']}/discovery-setup",
        headers=auth(token),
        json={
            "preview_hash": discovery_action["preview_hash"],
            "target_document_count": 3,
            "target_batch_size": 2,
            "keep_families_together": False,
        },
    )
    assert discovery_started.status_code == 202, discovery_started.text
    assert discovery_started.json()["status"] == "RUNNING"
    assert discovery_started.json()["progress_summary"]["discovery_qa_state"] == "MATERIALIZING_BATCH_SET"
    assert discovery_started.json()["progress_summary"]["discovery_qa"]["selected_document_count"] == 3
    assert search_requests[0]["excluded_document_ids"] == set()
    first_batch_set_id = discovery_started.json()["progress_summary"]["discovery_qa"]["batch_set_id"]
    with TestingSessionLocal() as db:
        run_model = db.get(ReviewProgramRun, uuid.UUID(run_id))
        assert run_model is not None
        pinned_setup = run_model.progress_summary["qa_task_setup"]
        task_version = db.get(MatterAnalysisTaskVersion, uuid.UUID(pinned_setup["task_version_id"]))
        assert task_version is not None
        task, replacement = append_analysis_task_version(
            db,
            task_id=task_version.matter_analysis_task_id,
            actor_user_id=user_id,
            definition_markdown=f"{task_version.definition_markdown}\n\nCorrected task version.",
            based_on_version=task_version.version,
            decision_provider=None,
            destination_metadata_definition_ids=None,
        )
        replacement.compilation_status = "READY"
        replacement.decision_specification = task_version.decision_specification
        replacement.specification_content_hash = task_version.specification_content_hash
        replacement.input_contract = task_version.input_contract
        replacement.output_contract = task_version.output_contract
        replacement.evidence_policy = task_version.evidence_policy
        replacement.routing_policy = task_version.routing_policy
        replacement.validation_report = task_version.validation_report
        _, replacement = publish_analysis_task_version(
            db,
            task_id=task.id,
            version_number=replacement.version,
            actor_user_id=user_id,
        )
        replacement_id = replacement.id
        db.commit()

    reset_payload = {"idempotency_key": "reset-first-discovery", "reason": "Correct the discovery setup"}
    active_reset = client.post(
        f"{runs_url}/{run_id}/reset-discovery-qa",
        headers=auth(token),
        json=reset_payload,
    )
    assert active_reset.status_code == 409, active_reset.text
    assert "Cancel Discovery Q&A before resetting it" in active_reset.text

    cancel_payload = {"idempotency_key": "cancel-first-discovery", "reason": "Correct the discovery setup"}
    canceled = client.post(
        f"{runs_url}/{run_id}/cancel-discovery-qa",
        headers=auth(token),
        json=cancel_payload,
    )
    assert canceled.status_code == 200, canceled.text
    assert canceled.json()["status"] == "WAITING_FOR_USER"
    assert canceled.json()["current_stage"] == "DISCOVERY_QA"
    assert canceled.json()["progress_summary"]["discovery_qa_state"] == "CANCELED"
    assert canceled.json()["progress_summary"]["discovery_qa"]["batch_set_id"] == first_batch_set_id
    assert canceled.json()["stage_attempts"][-1]["status"] == "CANCELED"
    with TestingSessionLocal() as db:
        canceled_set = db.get(AnalysisTaskBatchSet, uuid.UUID(first_batch_set_id))
        canceled_child = db.scalar(
            select(ReviewProgramChild).where(
                ReviewProgramChild.run_id == uuid.UUID(run_id),
                ReviewProgramChild.child_id == uuid.UUID(first_batch_set_id),
            )
        )
        assert canceled_set is not None and canceled_set.status == "CANCELED"
        assert canceled_child is not None and canceled_child.status == "CANCELED"

    repeated_cancel = client.post(
        f"{runs_url}/{run_id}/cancel-discovery-qa",
        headers=auth(token),
        json=cancel_payload,
    )
    assert repeated_cancel.status_code == 200, repeated_cancel.text

    reset = client.post(
        f"{runs_url}/{run_id}/reset-discovery-qa",
        headers=auth(token),
        json=reset_payload,
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()["status"] == "WAITING_FOR_USER"
    assert reset.json()["current_stage"] == "DISCOVERY_QA"
    assert reset.json()["current_discovery_round"] == 0
    assert "discovery_qa" not in reset.json()["progress_summary"]
    assert reset.json()["progress_summary"]["accepted_qa_task"]["task_version_id"] == str(replacement_id)
    assert len(reset.json()["progress_summary"]["accepted_qa_task"]["execution_profiles"]) == 2
    reset_action = next(action for action in reset.json()["actions"] if action["status"] == "OPEN")
    assert reset_action["action_type"] == "DISCOVERY_QA_SETUP"
    with TestingSessionLocal() as db:
        archived_set = db.get(AnalysisTaskBatchSet, uuid.UUID(first_batch_set_id))
        archived_child = db.scalar(
            select(ReviewProgramChild).where(
                ReviewProgramChild.run_id == uuid.UUID(run_id),
                ReviewProgramChild.child_id == uuid.UUID(first_batch_set_id),
            )
        )
        assert archived_set is not None and archived_set.status == "ARCHIVED"
        assert archived_child is not None and archived_child.status == "ARCHIVED"

    repeated_reset = client.post(
        f"{runs_url}/{run_id}/reset-discovery-qa",
        headers=auth(token),
        json=reset_payload,
    )
    assert repeated_reset.status_code == 200, repeated_reset.text
    assert len(repeated_reset.json()["stage_attempts"]) == len(reset.json()["stage_attempts"])

    with TestingSessionLocal() as db:
        replacement = db.get(MatterAnalysisTaskVersion, replacement_id)
        assert replacement is not None
        task, post_reset_replacement = append_analysis_task_version(
            db,
            task_id=replacement.matter_analysis_task_id,
            actor_user_id=user_id,
            definition_markdown=f"{replacement.definition_markdown}\n\nCorrected after reset.",
            based_on_version=replacement.version,
            decision_provider=None,
            destination_metadata_definition_ids=None,
        )
        post_reset_replacement.compilation_status = "READY"
        post_reset_replacement.decision_specification = replacement.decision_specification
        post_reset_replacement.specification_content_hash = replacement.specification_content_hash
        post_reset_replacement.input_contract = replacement.input_contract
        post_reset_replacement.output_contract = replacement.output_contract
        post_reset_replacement.evidence_policy = replacement.evidence_policy
        post_reset_replacement.routing_policy = replacement.routing_policy
        post_reset_replacement.validation_report = replacement.validation_report
        _, post_reset_replacement = publish_analysis_task_version(
            db,
            task_id=task.id,
            version_number=post_reset_replacement.version,
            actor_user_id=user_id,
        )
        post_reset_replacement_id = post_reset_replacement.id
        db.commit()

    discovery_started = client.post(
        f"{runs_url}/{run_id}/actions/{reset_action['id']}/discovery-setup",
        headers=auth(token),
        json={
            "preview_hash": reset_action["preview_hash"],
            "target_document_count": 3,
            "target_batch_size": 2,
            "keep_families_together": False,
        },
    )
    assert discovery_started.status_code == 202, discovery_started.text
    assert discovery_started.json()["progress_summary"]["accepted_qa_task"]["task_version_id"] == str(
        post_reset_replacement_id
    )
    assert len(discovery_started.json()["progress_summary"]["accepted_qa_task"]["execution_profiles"]) == 2
    assert search_requests[1]["excluded_document_ids"] == set()

    class DiscoveryReader:
        def __init__(self, manifest, *, actor_user_id):
            assert actor_user_id == user_id
            self.document_ids = manifest_populations[manifest.id]

        def rows(self, start, count):
            assert (start, count) == (0, len(self.document_ids))
            return [
                {"matter_document_id": str(document_id), "input_status": "READY"} for document_id in self.document_ids
            ]

    monkeypatch.setattr(batch_sets, "AnalysisInputManifestReader", DiscoveryReader)
    with TestingSessionLocal() as db:
        discovery_child = db.scalar(
            select(ReviewProgramChild).where(
                ReviewProgramChild.run_id == uuid.UUID(run_id),
                ReviewProgramChild.child_type == "ANALYSIS_TASK_BATCH_SET",
                ReviewProgramChild.status != "ARCHIVED",
            )
        )
        assert discovery_child is not None
        assert discovery_child.context["batching_policy"] == "PARTITIONED_SET"
        batch_set_workflow = db.scalar(select(WorkflowRun).where(WorkflowRun.job_id == discovery_child.child_id))
        assert batch_set_workflow is not None
        assert batch_set_workflow.notification_policy == "PARENT_MANAGED"
        assert batch_set_workflow.notification_parent_id == uuid.UUID(run_id)
        batch_sets.materialize_batch_set(
            db,
            discovery_child.child_id,
            batch_sets.get_settings().model_copy(update={"search_enabled": False}),
        )
        batch_sets.complete_batch_set_materialization(db, discovery_child.child_id)
        memberships = list(
            db.execute(
                select(
                    ReviewBatchDocument.review_batch_id,
                    ReviewBatchDocument.matter_document_id,
                ).where(ReviewBatchDocument.analysis_task_batch_set_id == discovery_child.child_id)
            ).all()
        )
        assert len(memberships) == len(document_ids)
        assert {document_id for _, document_id in memberships} == set(document_ids)
        assert len({batch_id for batch_id, _ in memberships}) == 2
        db.commit()

    running_profiles = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert running_profiles.status_code == 200, running_profiles.text
    assert running_profiles.json()["current_stage"] == "DISCOVERY_QA"
    assert running_profiles.json()["progress_summary"]["discovery_qa_state"] == "RUNNING_PROFILES"
    assert len(running_profiles.json()["progress_summary"]["discovery_qa"]["batch_set_run_ids"]) == 2
    assert published_populations == [document_ids, document_ids]

    with TestingSessionLocal() as db:
        profile_run_ids = list(
            db.scalars(
                select(ReviewProgramChild.child_id)
                .where(
                    ReviewProgramChild.run_id == uuid.UUID(run_id),
                    ReviewProgramChild.child_type == "ANALYSIS_TASK_BATCH_SET_RUN",
                )
                .order_by(ReviewProgramChild.created_at, ReviewProgramChild.id)
            )
        )
        profile_runs = [db.get(AnalysisTaskBatchSetRun, run_id_) for run_id_ in profile_run_ids]
        assert all(item is not None for item in profile_runs)
        assert all(
            item.configuration_snapshot["max_concurrency"] == get_settings().qa_batch_concurrency
            for item in profile_runs
            if item is not None
        )
        profile_batch_ids = [
            {
                child.review_batch_id
                for child in db.scalars(
                    select(AnalysisTaskBatchSetRunChild).where(
                        AnalysisTaskBatchSetRunChild.batch_set_run_id == profile_run.id
                    )
                )
            }
            for profile_run in profile_runs
            if profile_run is not None
        ]
        assert profile_batch_ids[0] == profile_batch_ids[1]
        complete_discovery_profile_run(
            db,
            profile_run=profile_runs[0],
            destination_id=destination_id,
            value=True,
        )
        complete_discovery_profile_run(
            db,
            profile_run=profile_runs[1],
            destination_id=destination_id,
            value=False,
            failed_child_ordinal=1,
        )
        db.commit()

    failed_discovery = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert failed_discovery.status_code == 200, failed_discovery.text
    assert failed_discovery.json()["status"] == "FAILED"
    assert failed_discovery.json()["failure_retriable"] is True
    assert failed_discovery.json()["failure_code"] == "DISCOVERY_QA_PROFILE_FAILED"

    with TestingSessionLocal() as db:
        failed_profile = db.get(AnalysisTaskBatchSetRun, profile_run_ids[1])
        assert failed_profile is not None
        retry_workflow = batch_set_runs.retry_batch_set_run(
            db,
            failed_profile,
            actor_user_id=user_id,
        )
        assert retry_workflow.notification_policy == "PARENT_MANAGED"
        assert retry_workflow.notification_parent_id == uuid.UUID(run_id)
        db.commit()

    with TestingSessionLocal() as db:
        failed_profile = db.get(AnalysisTaskBatchSetRun, profile_run_ids[1])
        assert failed_profile is not None
        transition_job_execution(
            db,
            job_type=ANALYSIS_TASK_BATCH_SET_RUN_JOB_TYPE,
            job_id=failed_profile.id,
            status="RUNNING",
        )
        retry_children = list(
            db.scalars(
                select(AnalysisTaskBatchSetRunChild)
                .where(AnalysisTaskBatchSetRunChild.batch_set_run_id == failed_profile.id)
                .order_by(AnalysisTaskBatchSetRunChild.ordinal)
            )
        )
        assert [child.status for child in retry_children] == ["PENDING", "COMPLETED"]
        complete_discovery_profile_child(
            db,
            child=retry_children[0],
            destination_id=destination_id,
            value=False,
        )
        batch_set_runs.complete_batch_set_run(db, failed_profile.id)
        db.commit()

    support_state = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert support_state.status_code == 200, support_state.text
    assert support_state.json()["status"] == "WAITING_FOR_USER"
    assert support_state.json()["current_stage"] == "ISSUE_SUPPORT_DECISION"
    analysis = support_state.json()["progress_summary"]["discovery_analysis"]
    assert len(analysis["source_batches"]) == analysis["batch_count"]
    assert all(item["id"] and item["name"] for item in analysis["source_batches"])
    assert len(analysis["execution_profiles"]) == 2
    assert all(item["name"] and item["resolved_model"] for item in analysis["execution_profiles"])
    assert analysis["overall"] == {
        "exact_count": 0,
        "partial_count": 0,
        "disagreement_count": 3,
        "incomplete_count": 0,
    }
    assert analysis["support_status"] == "INSUFFICIENT"
    assert {item["value_key"] for item in analysis["low_support"]} == {"true", "false"}
    support_action = next(action for action in support_state.json()["actions"] if action["status"] == "OPEN")
    assert {choice["key"] for choice in support_action["allowed_choices"]} == {
        "SUPPLEMENT",
        "IGNORE_LOW_SUPPORT",
        "REFINE_DEFINITION",
        "STOP",
    }

    supplemental_documents = [uuid.UUID(value) for value in add_documents(matter["id"], user_id, count=2)]
    search_hits.extend(supplemental_documents)
    supplement = client.post(
        f"{runs_url}/{run_id}/actions/{support_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": support_action["preview_hash"],
            "choice_key": "SUPPLEMENT",
        },
    )
    assert supplement.status_code == 200, supplement.text
    assert supplement.json()["current_stage"] == "DISCOVERY_QA"
    assert supplement.json()["current_stage_ordinal"] == 6
    second_discovery_action = next(action for action in supplement.json()["actions"] if action["status"] == "OPEN")
    search_requests.clear()
    second_started = client.post(
        f"{runs_url}/{run_id}/actions/{second_discovery_action['id']}/discovery-setup",
        headers=auth(token),
        json={
            "preview_hash": second_discovery_action["preview_hash"],
            "target_document_count": 2,
            "target_batch_size": 2,
            "keep_families_together": False,
        },
    )
    assert second_started.status_code == 202, second_started.text
    assert second_started.json()["progress_summary"]["discovery_qa"]["round"] == 2
    assert published_populations == [document_ids, document_ids, supplemental_documents]
    assert search_requests[0]["excluded_document_ids"] == set(document_ids)

    with TestingSessionLocal() as db:
        discovery_children = list(
            db.scalars(
                select(ReviewProgramChild)
                .where(
                    ReviewProgramChild.run_id == uuid.UUID(run_id),
                    ReviewProgramChild.child_type == "ANALYSIS_TASK_BATCH_SET",
                    ReviewProgramChild.status != "ARCHIVED",
                )
                .order_by(ReviewProgramChild.created_at, ReviewProgramChild.id)
            )
        )
        assert len(discovery_children) == 2
        supplemental_set = db.get(AnalysisTaskBatchSet, discovery_children[-1].child_id)
        assert supplemental_set is not None
        provenance = supplemental_set.selection_definition["review_program"]
        assert provenance["excluded_prior_qa_document_count"] == len(document_ids)
        assert provenance["prior_discovery_batch_set_ids"] == [str(discovery_children[0].child_id)]

        batch_sets.materialize_batch_set(
            db,
            supplemental_set.id,
            batch_sets.get_settings().model_copy(update={"search_enabled": False}),
        )
        batch_sets.complete_batch_set_materialization(db, supplemental_set.id)
        db.commit()

    with TestingSessionLocal() as db:
        supplemental_profile_runs = list(
            db.scalars(
                select(AnalysisTaskBatchSetRun)
                .where(AnalysisTaskBatchSetRun.analysis_task_batch_set_id == supplemental_set.id)
                .order_by(AnalysisTaskBatchSetRun.execution_profile_id)
            )
        )
        assert len(supplemental_profile_runs) == 2
        complete_discovery_profile_run(
            db,
            profile_run=supplemental_profile_runs[0],
            destination_id=destination_id,
            value=True,
        )
        complete_discovery_profile_run(
            db,
            profile_run=supplemental_profile_runs[1],
            destination_id=destination_id,
            value=False,
        )
        db.commit()

    second_support_state = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert second_support_state.status_code == 200, second_support_state.text
    assert second_support_state.json()["current_stage"] == "ISSUE_SUPPORT_DECISION"
    second_analysis = second_support_state.json()["progress_summary"]["discovery_analysis"]
    assert second_analysis["overall"] == {
        "exact_count": 0,
        "partial_count": 0,
        "disagreement_count": 5,
        "incomplete_count": 0,
    }
    second_support_action = next(
        action for action in second_support_state.json()["actions"] if action["status"] == "OPEN"
    )
    limitations_accepted = client.post(
        f"{runs_url}/{run_id}/actions/{second_support_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": second_support_action["preview_hash"],
            "choice_key": "IGNORE_LOW_SUPPORT",
        },
    )
    assert limitations_accepted.status_code == 200, limitations_accepted.text
    assert limitations_accepted.json()["current_stage"] == "DISAGREEMENT_REVIEW"
    label_action = next(action for action in limitations_accepted.json()["actions"] if action["status"] == "OPEN")
    assert {choice["key"] for choice in label_action["allowed_choices"]} == {
        "USE_ALL_MODEL_CODES",
        "USE_OVERLAPPING_VALUES",
        "USE_EXACT_AGREEMENT",
        "REVIEW_DISAGREEMENTS",
        "STOP",
    }

    disagreement_review = client.post(
        f"{runs_url}/{run_id}/actions/{label_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": label_action["preview_hash"],
            "choice_key": "REVIEW_DISAGREEMENTS",
            "input": {"metadata_definition_ids": [str(destination_id)]},
        },
    )
    assert disagreement_review.status_code == 200, disagreement_review.text
    assert disagreement_review.json()["current_stage"] == "DISAGREEMENT_REVIEW"
    assert disagreement_review.json()["progress_summary"]["training_label_resolution"]["state"] == (
        "AWAITING_ADJUDICATION"
    )
    completion_action = next(action for action in disagreement_review.json()["actions"] if action["status"] == "OPEN")
    assert [choice["key"] for choice in completion_action["allowed_choices"]] == [
        "CONFIRM_ADJUDICATION",
        "CONFIRM_PARTIAL_ADJUDICATION",
        "USE_OVERLAPPING_VALUES",
        "USE_EXACT_AGREEMENT",
        "USE_ALL_MODEL_CODES",
        "STOP",
    ]
    premature_confirmation = client.post(
        f"{runs_url}/{run_id}/actions/{completion_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": completion_action["preview_hash"],
            "choice_key": "CONFIRM_ADJUDICATION",
        },
    )
    assert premature_confirmation.status_code == 409
    assert "not ready" in premature_confirmation.text
    with TestingSessionLocal() as db:
        difference_children = list(
            db.scalars(
                select(ReviewProgramChild).where(
                    ReviewProgramChild.run_id == uuid.UUID(run_id),
                    ReviewProgramChild.purpose == "DISCOVERY_DISAGREEMENT_REVIEW",
                )
            )
        )
        assert len(difference_children) == 1
        assert difference_children[0].context["batching_policy"] == "AD_HOC_BATCH"
        difference_batch = db.get(ReviewBatch, difference_children[0].child_id)
        assert difference_batch is not None
        assert difference_batch.selection_type == "COMPARISON_RESULT"
        assert difference_batch.source_batch_id is None
        assert difference_batch.selection_definition["aggregation"] == "FIELD"
        assert len(difference_batch.selection_definition["source_batches"]) == 3
        assert difference_batch.selection_definition["candidate_count"] == 5
        difference_workflow = db.scalar(
            select(WorkflowRun).where(
                WorkflowRun.job_type == REVIEW_BATCH_MATERIALIZATION_JOB_TYPE,
                WorkflowRun.job_id == difference_batch.id,
            )
        )
        assert difference_workflow is not None
        assert difference_workflow.notification_policy == "PARENT_MANAGED"
        assert difference_workflow.notification_parent_id == uuid.UUID(run_id)
        difference_batch_id = difference_batch.id
        run_model = db.get(ReviewProgramRun, uuid.UUID(run_id))
        assert run_model is not None
        cancellation_targets = cancel_review_program_discovery_children(
            db,
            run=run_model,
            actor_user_id=user_id,
        )
        assert cancellation_targets[3] == [difference_workflow.dbos_workflow_id]
        db.rollback()
        difference_batch = db.get(ReviewBatch, difference_batch_id)
        assert difference_batch is not None and difference_batch.status == "QUEUED"
        review_batches.materialize_review_batch(
            db,
            difference_batch.id,
            batch_sets.get_settings().model_copy(update={"search_enabled": False}),
        )
        review_batches.complete_review_batch_execution(db, difference_batch.id)
        db.commit()

    live_completion = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert live_completion.status_code == 200, live_completion.text
    live_action = next(action for action in live_completion.json()["actions"] if action["status"] == "OPEN")
    live_batches = live_action["decision_context"]["training_label_resolution"]["difference_batches"]
    assert live_batches == [
        {
            "id": str(difference_batch_id),
            "name": live_batches[0]["name"],
            "status": "READY",
            "document_count": 5,
            "assigned_user_id": str(user_id),
            "reviewer_coding_id": None,
            "reviewer_coding_revision": None,
            "completed_document_count": 0,
        }
    ]
    empty_partial_confirmation = client.post(
        f"{runs_url}/{run_id}/actions/{live_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": live_action["preview_hash"],
            "choice_key": "CONFIRM_PARTIAL_ADJUDICATION",
        },
    )
    assert empty_partial_confirmation.status_code == 409
    assert "No completed human decisions" in empty_partial_confirmation.text

    with TestingSessionLocal() as db:
        difference_batch = db.get(ReviewBatch, difference_batch_id)
        assert difference_batch is not None
        first_difference_document_id = db.scalar(
            select(ReviewBatchDocument.matter_document_id)
            .where(ReviewBatchDocument.review_batch_id == difference_batch.id)
            .order_by(ReviewBatchDocument.sequence_number)
        )
        aggregate_source_batch_ids = {
            item["source_batch_id"] for item in difference_batch.selection_definition["source_batches"]
        }
    assert first_difference_document_id is not None
    disagreement_context = client.get(
        f"/v1/matters/{matter['id']}/review-batches/{difference_batch_id}/disagreements/documents/"
        f"{first_difference_document_id}",
        headers=auth(token),
    )
    assert disagreement_context.status_code == 200, disagreement_context.text
    assert disagreement_context.json()["source_batch_id"] in aggregate_source_batch_ids
    assert len(disagreement_context.json()["sources"]) == 2

    with TestingSessionLocal() as db:
        difference_batch = db.get(ReviewBatch, difference_batch_id)
        assert difference_batch is not None
        difference_document_ids = list(
            db.scalars(
                select(ReviewBatchDocument.matter_document_id)
                .where(ReviewBatchDocument.review_batch_id == difference_batch.id)
                .order_by(ReviewBatchDocument.sequence_number)
            )
        )
        coding = ReviewBatchReviewerCoding(
            review_batch_id=difference_batch.id,
            reviewer_user_id=user_id,
            revision=0,
        )
        db.add(coding)
        db.flush()
        destination = db.get(MetadataDefinition, destination_id)
        program = db.get(ReviewProgram, uuid.UUID(program_id))
        assert destination is not None and program is not None
        append_reviewer_coding_revision(
            db,
            coding=coding,
            matter_document_id=difference_document_ids[0],
            status="COMPLETED",
            field_replacements=(ReviewerFieldReplacement(definition=destination, values=(True,)),),
            actor_user_id=user_id,
            tenant_id=program.tenant_id,
            matter_id=difference_batch.matter_id,
        )
        db.commit()

    adjudicated = client.post(
        f"{runs_url}/{run_id}/actions/{completion_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": completion_action["preview_hash"],
            "choice_key": "CONFIRM_PARTIAL_ADJUDICATION",
        },
    )
    assert adjudicated.status_code == 200, adjudicated.text
    assert adjudicated.json()["current_stage"] == "TRAINING_LABEL_FINALIZATION"
    finalization_action = next(action for action in adjudicated.json()["actions"] if action["status"] == "OPEN")
    assert finalization_action["decision_context"]["training_label_resolution"]["policy"] == (
        "ADJUDICATED_DISAGREEMENTS"
    )
    label_preview = finalization_action["decision_context"]["training_label_preview"]
    assert label_preview["policy"] == "ADJUDICATED_DISAGREEMENTS"
    assert label_preview["fields"][0]["display_name"] == "Responsive"
    assert label_preview["fields"][0]["basis"] == ("Exact model agreements plus completed human decisions")
    assert {value["value_key"] for value in label_preview["fields"][0]["values"]} == {
        "false",
        "true",
    }
    assert (
        finalization_action["decision_context"]["training_label_resolution"]["reconciliation_path"]
        == "PARTIAL_ADJUDICATION_EXCLUDE_UNRESOLVED"
    )
    assert (
        finalization_action["decision_context"]["training_label_resolution"]["difference_completed_document_count"] == 1
    )
    assert (
        finalization_action["decision_context"]["training_label_resolution"]["difference_unresolved_document_count"]
        == 4
    )
    assert finalization_action["decision_context"]["training_label_resolution"]["selected_metadata_definition_ids"] == [
        str(destination_id)
    ]
    assert (
        finalization_action["decision_context"]["training_label_resolution"]["adjudication_sources"][0][
            "reviewer_coding_revision"
        ]
        == 1
    )

    with TestingSessionLocal() as db:
        db.add(
            MatterEmbeddingJob(
                matter_id=uuid.UUID(matter["id"]),
                status="COMPLETED",
                workflow_id=f"review-program-embedding:{uuid.uuid4()}",
                configuration_hash="e" * 64,
                configuration={
                    "schema_version": 1,
                    "embedding": {
                        "model": "test/review-program-embedding",
                        "model_revision": "1",
                        "dimensions": 32,
                    },
                },
                embedding_model="test/review-program-embedding",
                embedding_model_revision="1",
                embedding_dimensions=32,
                embedding_normalized=True,
                total_count=5,
                batch_count=1,
                processed_count=5,
                embedded_count=5,
                skipped_count=0,
                failed_count=0,
                chunk_count=5,
                created_by_user_id=user_id,
                completed_at=utcnow(),
            )
        )
        db.commit()

    finalized = client.post(
        f"{runs_url}/{run_id}/actions/{finalization_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": finalization_action["preview_hash"],
            "choice_key": "FINALIZE",
            "input": {"classifier_metadata_definition_ids": [str(destination_id)]},
        },
    )
    assert finalized.status_code == 200, finalized.text
    assert finalized.json()["current_stage"] == "CLASSIFIER_TRAINING"
    assert finalized.json()["status"] == "RUNNING"
    training_labels = finalized.json()["progress_summary"]["training_labels"]
    assert training_labels["state"] == "FROZEN"
    assert training_labels["policy"] == "ADJUDICATED_DISAGREEMENTS"
    assert len(training_labels["content_hash"]) == 64
    assert len(training_labels["label_run_ids"]) == 6
    classifier_training = finalized.json()["progress_summary"]["classifier_training"]
    assert classifier_training["state"] == "RUNNING"
    assert len(classifier_training["models"]) == 1

    with TestingSessionLocal() as db:
        training_job = db.get(
            ClassificationTrainingJob,
            uuid.UUID(classifier_training["models"][0]["current_training_job_id"]),
        )
        assert training_job is not None
        workflow = db.get(WorkflowRun, training_job.current_workflow_run_id)
        assert workflow is not None
        assert workflow.notification_policy == "PARENT_MANAGED"
        assert workflow.notification_parent_type == "REVIEW_PROGRAM_RUN"
        assert workflow.notification_parent_id == uuid.UUID(run_id)
        configuration = db.get(
            ClassificationModelConfiguration,
            training_job.configuration_id,
        )
        assert configuration is not None
        sources = configuration.label_policy["allowed_sources"]
        assert len(sources) == 7
        assert sum(source["kind"] == "ACCEPTED_JEV" for source in sources) == 6
        assert sum(source["kind"] == "ADJUDICATED_REVIEW" for source in sources) == 1
        run_model = db.get(ReviewProgramRun, uuid.UUID(run_id))
        assert run_model is not None
        cancellation_targets = cancel_review_program_discovery_children(
            db,
            run=run_model,
            actor_user_id=user_id,
        )
        assert cancellation_targets[4] == [workflow.dbos_workflow_id]
        db.rollback()

    quality = {
        "schema_version": 1,
        "state": "COMPLETED",
        "quality_policy_version": "review-program-classifier-quality-v1",
        "quality_thresholds": {"primary_pr_auc": 0.7, "macro_f1": 0.6},
        "model_count": 1,
        "weak_model_count": 1,
        "weak_category_count": 1,
        "overall_quality": "WEAK",
        "models": [
            {
                **classifier_training["models"][0],
                "model_version_id": str(uuid.uuid4()),
                "quality": "WEAK",
                "metrics": {"primary_pr_auc": 0.61, "macro_f1": 0.55},
                "training_eligible_count": 5,
                "weak_categories": [{"class_key": "true", "reasons": ["LOW_F1"], "f1": 0.5}],
            }
        ],
    }
    monkeypatch.setattr(
        "app.review_programs._classifier_quality_snapshot",
        lambda *args, **kwargs: quality,
    )
    with TestingSessionLocal() as db:
        training_job = db.get(
            ClassificationTrainingJob,
            uuid.UUID(classifier_training["models"][0]["current_training_job_id"]),
        )
        assert training_job is not None
        transition_job_execution(
            db,
            job_type="CLASSIFICATION_TRAINING_JOB",
            job_id=training_job.id,
            status="RUNNING",
        )
        workflow = transition_job_execution(
            db,
            job_type="CLASSIFICATION_TRAINING_JOB",
            job_id=training_job.id,
            status="COMPLETED",
            progress_completed=training_job.progress_total,
        )
        project_review_program_classifier_training_terminal(
            db,
            training_job=training_job,
            workflow=workflow,
        )
        db.commit()

    classifier_review = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert classifier_review.status_code == 200, classifier_review.text
    assert classifier_review.json()["current_stage"] == "CLASSIFIER_REVIEW"
    assert classifier_review.json()["status"] == "WAITING_FOR_USER"
    review_action = next(action for action in classifier_review.json()["actions"] if action["status"] == "OPEN")
    assert review_action["decision_context"]["classifier_results"]["overall_quality"] == "WEAK"
    assert {choice["key"] for choice in review_action["allowed_choices"]} == {
        "ACCEPT_CLASSIFIERS",
        "IMPROVE_CLASSIFIERS",
        "STOP",
    }
    monkeypatch.setattr(
        "app.review_programs.decide_candidate",
        lambda db, *, classification_model_id, model_version_id, **kwargs: SimpleNamespace(
            id=uuid.uuid4(),
            classification_model_id=classification_model_id,
            model_version_id=model_version_id,
        ),
    )
    monkeypatch.setattr(
        "app.review_programs._discovery_query_class_support",
        lambda *args, **kwargs: {
            (destination_id, "true"): {
                "hurricane-disruption": {
                    "selected_document_count": 5,
                    "union_count": 3,
                    "intersection_count": 2,
                    "union_rate": 0.6,
                }
            }
        },
    )
    improvement_gate = client.post(
        f"{runs_url}/{run_id}/actions/{review_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": review_action["preview_hash"],
            "choice_key": "IMPROVE_CLASSIFIERS",
        },
    )
    assert improvement_gate.status_code == 200, improvement_gate.text
    assert improvement_gate.json()["current_stage"] == "CLASSIFIER_IMPROVEMENT"
    improvement_action = next(action for action in improvement_gate.json()["actions"] if action["status"] == "OPEN")
    assert improvement_action["action_type"] == "CLASSIFIER_IMPROVEMENT_SETUP"
    targets = improvement_action["decision_context"]["retrieval_plan"]["targets"]
    assert len(targets) == 1
    assert targets[0]["metadata_definition_id"] == str(destination_id)
    assert targets[0]["class_key"] == "true"
    assert targets[0]["criterion_key"] == "hurricane-disruption"

    improvement_documents = [uuid.UUID(value) for value in add_documents(matter["id"], user_id, count=2)]
    search_hits.extend(improvement_documents)
    improvement_payload = {
        "preview_hash": improvement_action["preview_hash"],
        "queries": [
            {
                "metadata_definition_id": targets[0]["metadata_definition_id"],
                "class_key": targets[0]["class_key"],
                "criterion_key": targets[0]["criterion_key"],
                "query": targets[0]["suggested_query"],
                "quota": 2,
                "expanded_query": None,
                "expanded_quota": 2,
            }
        ],
        "target_batch_size": 2,
        "keep_families_together": False,
    }
    improvement_preview = client.post(
        f"{runs_url}/{run_id}/actions/{improvement_action['id']}/classifier-improvement-preview",
        headers=auth(token),
        json=improvement_payload,
    )
    assert improvement_preview.status_code == 200, improvement_preview.text
    assert improvement_preview.json()["selected_document_count"] == 2
    improvement_started = client.post(
        f"{runs_url}/{run_id}/actions/{improvement_action['id']}/classifier-improvement-setup",
        headers=auth(token),
        json={
            **improvement_payload,
            "retrieval_preview_hash": improvement_preview.json()["retrieval_preview_hash"],
        },
    )
    assert improvement_started.status_code == 202, improvement_started.text
    assert improvement_started.json()["progress_summary"]["classifier_improvement_state"] == ("MATERIALIZING_BATCH_SET")
    assert published_populations[-1] == improvement_documents

    with TestingSessionLocal() as db:
        improvement_child = db.scalar(
            select(ReviewProgramChild).where(
                ReviewProgramChild.run_id == uuid.UUID(run_id),
                ReviewProgramChild.purpose == "CLASSIFIER_IMPROVEMENT_POPULATION",
            )
        )
        assert improvement_child is not None
        improvement_set = db.get(batch_sets.AnalysisTaskBatchSet, improvement_child.child_id)
        assert improvement_set is not None
        provenance = improvement_set.selection_definition["review_program"]
        assert provenance["queries"][0]["query"] == "hurricane disruption"
        assert provenance["queries"][0]["lane"] == "ACCEPTED_TARGET"
        assert provenance["excluded_prior_program_document_count"] == 5
        batch_sets.materialize_batch_set(
            db,
            improvement_set.id,
            batch_sets.get_settings().model_copy(update={"search_enabled": False}),
        )
        batch_sets.complete_batch_set_materialization(db, improvement_set.id)
        db.commit()

    with TestingSessionLocal() as db:
        improvement_profile_runs = list(
            db.scalars(
                select(AnalysisTaskBatchSetRun)
                .where(AnalysisTaskBatchSetRun.analysis_task_batch_set_id == improvement_set.id)
                .order_by(AnalysisTaskBatchSetRun.execution_profile_id)
            )
        )
        assert len(improvement_profile_runs) == 2
        for profile_run in improvement_profile_runs:
            complete_discovery_profile_run(
                db,
                profile_run=profile_run,
                destination_id=destination_id,
                value=True,
            )
        db.commit()

    improved_support = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert improved_support.status_code == 200, improved_support.text
    assert improved_support.json()["current_stage"] == "ISSUE_SUPPORT_DECISION"
    assert len(improved_support.json()["progress_summary"]["discovery_analysis"]["profile_run_ids"]) == 6
    improved_support_action = next(
        action for action in improved_support.json()["actions"] if action["status"] == "OPEN"
    )
    improved_labels = client.post(
        f"{runs_url}/{run_id}/actions/{improved_support_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": improved_support_action["preview_hash"],
            "choice_key": "IGNORE_LOW_SUPPORT",
        },
    )
    assert improved_labels.status_code == 200, improved_labels.text
    improved_label_action = next(action for action in improved_labels.json()["actions"] if action["status"] == "OPEN")
    selected_labels = client.post(
        f"{runs_url}/{run_id}/actions/{improved_label_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": improved_label_action["preview_hash"],
            "choice_key": "USE_OVERLAPPING_VALUES",
        },
    )
    assert selected_labels.status_code == 200, selected_labels.text
    assert selected_labels.json()["progress_summary"]["training_label_resolution"]["policy"] == ("OVERLAPPING_VALUES")
    second_finalization_action = next(
        action for action in selected_labels.json()["actions"] if action["status"] == "OPEN"
    )
    second_finalized = client.post(
        f"{runs_url}/{run_id}/actions/{second_finalization_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": second_finalization_action["preview_hash"],
            "choice_key": "FINALIZE",
            "input": {"classifier_metadata_definition_ids": [str(destination_id)]},
        },
    )
    assert second_finalized.status_code == 200, second_finalized.text
    second_training = second_finalized.json()["progress_summary"]["classifier_training"]
    assert (
        second_training["models"][0]["classification_model_id"]
        == (classifier_training["models"][0]["classification_model_id"])
    )
    assert second_training["models"][0]["configuration_id"] != (classifier_training["models"][0]["configuration_id"])

    with TestingSessionLocal() as db:
        second_training_job = db.get(
            ClassificationTrainingJob,
            uuid.UUID(second_training["models"][0]["current_training_job_id"]),
        )
        assert second_training_job is not None
        transition_job_execution(
            db,
            job_type="CLASSIFICATION_TRAINING_JOB",
            job_id=second_training_job.id,
            status="RUNNING",
        )
        second_workflow = transition_job_execution(
            db,
            job_type="CLASSIFICATION_TRAINING_JOB",
            job_id=second_training_job.id,
            status="COMPLETED",
            progress_completed=second_training_job.progress_total,
        )
        project_review_program_classifier_training_terminal(
            db,
            training_job=second_training_job,
            workflow=second_workflow,
        )
        db.commit()

    second_classifier_review = client.get(f"{runs_url}/{run_id}", headers=auth(token))
    assert second_classifier_review.status_code == 200, second_classifier_review.text
    second_review_action = next(
        action for action in second_classifier_review.json()["actions"] if action["status"] == "OPEN"
    )
    accepted_classifiers = client.post(
        f"{runs_url}/{run_id}/actions/{second_review_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": second_review_action["preview_hash"],
            "choice_key": "ACCEPT_CLASSIFIERS",
        },
    )
    assert accepted_classifiers.status_code == 200, accepted_classifiers.text
    assert accepted_classifiers.json()["current_stage"] == "WHOLE_COLLECTION_SCORING"
    assert len(accepted_classifiers.json()["progress_summary"]["accepted_classifiers"]["approvals"]) == 1
    skipped_stages = accepted_classifiers.json()["progress_summary"]["skipped_stages"]
    assert skipped_stages[-1]["stage_key"] == "CLASSIFIER_IMPROVEMENT"
    assert skipped_stages[-1]["reason_code"] == "CLASSIFIERS_ACCEPTED_AS_IS"
    scoring_action = next(action for action in accepted_classifiers.json()["actions"] if action["status"] == "OPEN")
    assert scoring_action["action_type"] == "WHOLE_COLLECTION_SCORING"
    assert [choice["key"] for choice in scoring_action["allowed_choices"]] == [
        "START_SCORING",
        "STOP",
    ]
    assert scoring_action["decision_context"]["scoring_plan"]["model_count"] == 1
    assert scoring_action["decision_context"]["scoring_plan"]["models"][0]["field_name"] == ("Responsive")

    started_scoring = client.post(
        f"{runs_url}/{run_id}/actions/{scoring_action['id']}/resolve",
        headers=auth(token),
        json={
            "preview_hash": scoring_action["preview_hash"],
            "choice_key": "START_SCORING",
        },
    )
    assert started_scoring.status_code == 200, started_scoring.text
    assert started_scoring.json()["status"] == "RUNNING"
    scoring_progress = started_scoring.json()["progress_summary"]["whole_collection_scoring"]
    assert scoring_progress["state"] == "PREPARING_INPUTS"
    assert scoring_progress["status_detail"] == "Preparing immutable whole-matter scoring inputs."

    canceled = client.post(
        f"{runs_url}/{run_id}/cancel",
        headers=auth(token),
        json={"idempotency_key": "cancel-proof", "reason": "Synthetic proof complete"},
    )
    assert canceled.status_code == 200, canceled.text
    assert canceled.json()["status"] == "CANCELED"
    repeated_cancel = client.post(
        f"{runs_url}/{run_id}/cancel",
        headers=auth(token),
        json={"idempotency_key": "cancel-proof", "reason": "Synthetic proof complete"},
    )
    assert repeated_cancel.status_code == 200, repeated_cancel.text

    with TestingSessionLocal() as db:
        training_job = db.get(
            ClassificationTrainingJob,
            uuid.UUID(classifier_training["models"][0]["current_training_job_id"]),
        )
        assert training_job is not None
        assert training_job.status == "COMPLETED"

    with TestingSessionLocal() as db:
        discovery_children = list(
            db.scalars(
                select(ReviewProgramChild)
                .where(
                    ReviewProgramChild.run_id == uuid.UUID(run_id),
                    ReviewProgramChild.child_type == "ANALYSIS_TASK_BATCH_SET",
                )
                .order_by(ReviewProgramChild.created_at, ReviewProgramChild.id)
            )
        )
        assert len(discovery_children) == 4
        assert sum(child.status == "ARCHIVED" for child in discovery_children) == 1
        profile_run_ids = list(
            db.scalars(
                select(ReviewProgramChild.child_id).where(
                    ReviewProgramChild.run_id == uuid.UUID(run_id),
                    ReviewProgramChild.child_type == "ANALYSIS_TASK_BATCH_SET_RUN",
                )
            )
        )
        profile_runs = list(
            db.scalars(select(AnalysisTaskBatchSetRun).where(AnalysisTaskBatchSetRun.id.in_(profile_run_ids)))
        )
        assert len(profile_runs) == 6
        assert {item.status for item in profile_runs} == {"COMPLETED"}
        difference_batch = db.get(ReviewBatch, difference_batch_id)
        assert difference_batch is not None
        assert difference_batch.status == "READY"
        assert (
            db.scalar(
                select(func.count())
                .select_from(ReviewProgramEvent)
                .where(
                    ReviewProgramEvent.program_id == uuid.UUID(program_id),
                    ReviewProgramEvent.idempotency_key.like("assessment-terminal:%:COMPLETED"),
                )
            )
            == 2
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(Notification)
                .where(
                    Notification.source_type == "review_program_run",
                    Notification.source_id == uuid.UUID(run_id),
                    Notification.type_key == "review_program.stopped",
                )
            )
            == 1
        )


def test_cancel_program_stops_live_definition_assessment(
    client: TestClient,
    root_token: str,
    root_admin,
) -> None:
    _, _, matter, token = review_program_workspace(client, root_token)
    enable_definition_assessments(matter["id"], root_admin)
    program = client.post(
        f"/v1/matters/{matter['id']}/review-programs",
        headers=auth(token),
        json={"key": "cancel-live-assessment", "name": "Cancel live assessment"},
    ).json()
    runs_url = f"/v1/matters/{matter['id']}/review-programs/{program['id']}/runs"
    started = client.post(
        runs_url,
        headers=auth(token),
        json={"idempotency_key": "cancel-live-assessment"},
    ).json()
    setup_action = next(action for action in started["actions"] if action["status"] == "OPEN")
    assessing = client.post(
        f"{runs_url}/{started['id']}/actions/{setup_action['id']}/definition-setup",
        headers=auth(token),
        json={
            "preview_hash": setup_action["preview_hash"],
            "mode": "CREATE",
            "definition_key": "cancel-live-definition",
            "name": "Cancel live definition",
            "content_markdown": "# Review instructions\n\nIssue: hurricane response.",
            "assessment_target_document_count": 10,
        },
    )
    assert assessing.status_code == 200, assessing.text
    assessment_id = uuid.UUID(assessing.json()["progress_summary"]["current_assessment_id"])

    canceled = client.post(
        f"{runs_url}/{started['id']}/cancel",
        headers=auth(token),
        json={"idempotency_key": "cancel-live", "reason": "Stop the program"},
    )
    assert canceled.status_code == 200, canceled.text
    assert canceled.json()["status"] == "CANCELED"
    with TestingSessionLocal() as db:
        assessment = db.get(MatterDefinitionAssessmentRun, assessment_id)
        assert assessment is not None
        assert assessment.status == "CANCELED"
        assert assessment.canceled_at is not None
        workflow = db.get(WorkflowRun, assessment.workflow_run_id)
        assert workflow is not None
        assert workflow.status == "CANCELED"
        assert workflow.cancel_requested_at is not None
        child = db.scalar(
            select(ReviewProgramChild).where(
                ReviewProgramChild.run_id == uuid.UUID(started["id"]),
                ReviewProgramChild.child_id == assessment_id,
            )
        )
        assert child is not None
        assert child.status == "CANCELED"
