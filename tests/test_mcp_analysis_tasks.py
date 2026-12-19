import uuid
from datetime import datetime, timezone

from conftest import TestingSessionLocal, call_mcp_tool
from fastapi.testclient import TestClient
from test_authorization import create_matter, create_tenant, login
from test_fact_development_tasks import _create_published_guidance
from test_review_batches import add_documents, auth

from app.job_executions import ANALYSIS_TASK_BATCH_RUN_JOB_TYPE
from app.models import JobArchive, MatterAnalysisTaskRun, ReviewBatchRun, ReviewDecisionResult, User, WorkflowRun


def test_mcp_lists_and_reads_existing_analysis_results_with_batch_access(
    mcp_client: TestClient,
    root_token: str,
    root_admin: User,
) -> None:
    client = mcp_client
    tenant = create_tenant(client, root_token, slug="mcp-task-inspection")
    tenant_id = tenant["tenant"]["id"]
    client_record, matter = create_matter(client, root_token, tenant_id)
    matter_id = matter["id"]
    headers = auth(root_token)
    document_id = add_documents(matter_id, root_admin.id, count=1)[0]

    def create_task(key: str, task_type: str, **extra) -> dict:
        response = client.post(
            f"/v1/matters/{matter_id}/analysis-tasks",
            headers=headers,
            json={"key": key, "name": key, "task_type": task_type, "definition_markdown": "# Find contracts", **extra},
        )
        assert response.status_code == 201, response.text
        return response.json()

    qa_task = create_task("contract_review", "QUESTION_ANSWERING")
    guidance = _create_published_guidance(client, root_token, matter_id)
    fact_task = create_task("contract_facts", "FACT_DEVELOPMENT", review_guidance_id=guidance["id"])
    password = "long-enough-reviewer-password"
    user = client.post(
        f"/v1/tenants/{tenant_id}/users",
        headers=headers,
        json={"email": "qa-reader@example.com", "display_name": "QA Reader", "password": password},
    )
    assert user.status_code == 201, user.text
    roles = client.get(f"/v1/tenants/{tenant_id}/roles", headers=headers).json()
    reviewer_role = next(role for role in roles if role["key"] == "REVIEWER")
    grant = client.post(
        f"/v1/tenants/{tenant_id}/authorization-grants",
        headers=headers,
        json={
            "subject": {"type": "USER", "id": user.json()["id"]},
            "scope": {"type": "MATTER", "id": matter_id},
            "role_id": reviewer_role["id"],
        },
    )
    assert grant.status_code == 201, grant.text
    reviewer_token = login(client, "qa-reader@example.com", password)

    run_ids = {}
    batch_ids = {}
    for name in ("visible", "private", "archived"):
        batch_body = {"name": name, "selection_type": "ALL_MATTER"}
        if name == "private":
            batch_body["assigned_user_id"] = tenant["initial_admin"]["id"]
        batch = client.post(f"/v1/matters/{matter_id}/review-batches", headers=headers, json=batch_body)
        assert batch.status_code == 202, batch.text
        batch_id = uuid.UUID(batch.json()["id"])
        batch_ids[name] = str(batch_id)
        run_id = uuid.uuid4()
        run_ids[name] = str(run_id)
        with TestingSessionLocal() as db:
            workflow = WorkflowRun(
                tenant_id=uuid.UUID(tenant_id),
                client_id=uuid.UUID(client_record["id"]),
                matter_id=uuid.UUID(matter_id),
                job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
                job_id=run_id,
                workflow_key="question_answering_v1",
                code_version="1",
                dbos_workflow_id=f"test:{run_id}",
                status="COMPLETED",
                initiated_by_user_id=root_admin.id,
                current_stage="COMPLETED",
                progress_completed=1,
                progress_total=1,
                progress_unit="documents",
            )
            db.add(workflow)
            db.flush()
            db.add(
                ReviewBatchRun(
                    id=run_id,
                    review_batch_id=batch_id,
                    run_type="WORKFLOW",
                    purpose="REVIEW",
                    status="COMPLETED",
                    configuration_snapshot={"task_id": qa_task["id"], "task_version": 1},
                    processed_document_count=1,
                    workflow_run_record_id=workflow.id,
                    current_workflow_run_id=workflow.id,
                    initiated_by_user_id=root_admin.id,
                )
            )
            db.flush()
            now = datetime.now(timezone.utc)
            db.add(
                ReviewDecisionResult(
                    review_batch_run_id=run_id,
                    workflow_run_id=workflow.id,
                    matter_document_id=uuid.UUID(document_id),
                    matter_analysis_task_version_id=uuid.UUID(qa_task["version"]["id"]),
                    definition_content_hash="a" * 64,
                    specification_content_hash="a" * 64,
                    source_artifact_id=uuid.uuid4(),
                    source_content_hash="a" * 64,
                    state_content_hash="a" * 64,
                    question_set_hash="a" * 64,
                    decision_policy_hash="a" * 64,
                    raw_answer_hash="a" * 64,
                    policy_evaluation_hash="a" * 64,
                    engine_key="test",
                    provider="test",
                    model="test",
                    paragraph_map_version="v1",
                    status="COMPLETED",
                    answers={"has_contract": {"type": "noul", "noul": 0.9}},
                    evidence={"has_contract": {"paragraphs": [2]}},
                    started_at=now,
                    completed_at=now,
                )
            )
            if name == "archived":
                db.add(
                    JobArchive(
                        job_type=ANALYSIS_TASK_BATCH_RUN_JOB_TYPE,
                        job_id=run_id,
                        tenant_id=uuid.UUID(tenant_id),
                        matter_id=uuid.UUID(matter_id),
                        archived_by_user_id=root_admin.id,
                    )
                )
            db.commit()

    with TestingSessionLocal() as db:
        fact_run = MatterAnalysisTaskRun(
            tenant_id=uuid.UUID(tenant_id),
            matter_id=uuid.UUID(matter_id),
            matter_analysis_task_id=uuid.UUID(fact_task["id"]),
            matter_analysis_task_version_id=uuid.UUID(fact_task["version"]["id"]),
            run_kind="FACT_DEVELOPMENT",
            scope_type="MATTER",
            scope_id=uuid.UUID(matter_id),
            idempotency_key="test-fact-inspection",
            workflow_id="test-fact-inspection",
            status="COMPLETED",
            current_stage="COMPLETED",
            population_document_count=1,
            report={"counts": {"documents_with_facts": 1}},
            created_by_user_id=root_admin.id,
        )
        db.add(fact_run)
        db.commit()
        fact_run_id = str(fact_run.id)

    catalog = call_mcp_tool(client, reviewer_token, "list_analysis_tasks", matter_id=matter_id, limit=1)[
        "structuredContent"
    ]
    assert [task["id"] for task in catalog["tasks"]] == [fact_task["id"]]
    assert catalog["next_offset"] == 1
    qa_scope = {"matter_id": matter_id, "task_id": qa_task["id"]}
    denied_launch = call_mcp_tool(
        client,
        reviewer_token,
        "start_analysis_task_run",
        **qa_scope,
        batch_id=batch_ids["visible"],
        idempotency_key="reviewer-launch",
    )
    assert denied_launch["isError"] and "Permission required: batch.run_analysis" in denied_launch["content"][0]["text"]
    wrong_batch = call_mcp_tool(
        client, root_token, "start_analysis_task_run", **qa_scope, batch_id=str(uuid.uuid4()), idempotency_key="bad-batch"
    )
    assert wrong_batch["isError"] and "404: Review batch not found" in wrong_batch["content"][0]["text"]
    runs = call_mcp_tool(client, reviewer_token, "list_analysis_task_runs", **qa_scope)["structuredContent"]["runs"]
    assert [run["run_id"] for run in runs] == [run_ids["visible"]]
    assert runs[0]["status"] == "COMPLETED" and runs[0]["progress_total"] == 1
    visible = call_mcp_tool(
        client,
        reviewer_token,
        "get_question_answering_result",
        **qa_scope,
        run_id=run_ids["visible"],
        document_id=document_id,
    )["structuredContent"]
    assert visible["answers"] == {"has_contract": {"type": "noul", "noul": 0.9}}
    assert visible["evidence"] == {"has_contract": {"paragraphs": [2]}}
    for run_id in (run_ids["private"], run_ids["archived"]):
        denied = call_mcp_tool(
            client, reviewer_token, "get_question_answering_result", **qa_scope, run_id=run_id, document_id=document_id
        )
        assert denied["isError"] and "structuredContent" not in denied

    fact_scope = {"matter_id": matter_id, "task_id": fact_task["id"], "run_id": fact_run_id}
    assert call_mcp_tool(client, reviewer_token, "list_analysis_task_runs", **fact_scope)["isError"]
    fact = call_mcp_tool(client, root_token, "list_analysis_task_runs", **fact_scope)["structuredContent"]["runs"]
    assert fact[0]["result_counts"] == {"documents_with_facts": 1}
