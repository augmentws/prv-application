from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from conftest import TestingSessionLocal, call_mcp_tool
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_authorization import create_tenant, login
from test_review_batches import add_documents, auth, create_matter

from app.config import get_settings
from app.job_executions import REVIEW_BATCH_MATERIALIZATION_JOB_TYPE
from app.models import (
    AuditRecord,
    MatterDocument,
    ReviewBatch,
    ReviewBatchDocument,
    SearchIndexGeneration,
    WorkflowRun,
    utcnow,
)
from app.routers.review_batches import create_review_batch_from_selection
from app.security import decode_token

PREVIEW = "preview_review_batch_creation"
CONFIRM = "confirm_review_batch_creation"


@pytest.fixture
def selected_hits(mcp_client: TestClient, root_token: str, root_admin, monkeypatch):
    tenant = create_tenant(mcp_client, root_token, slug="mcp-batch-create")
    tenant_id = tenant["tenant"]["id"]
    matter_id = create_matter(mcp_client, root_token, tenant_id)
    document_ids = add_documents(matter_id, root_admin.id, count=3)
    with TestingSessionLocal() as db:
        db.add(
            SearchIndexGeneration(
                matter_id=UUID(matter_id),
                generation=1,
                index_name=f"test-{matter_id}-v1",
                alias_name=f"test-{matter_id}",
                schema_hash="a" * 64,
                status="ACTIVE",
                document_count=len(document_ids),
                schema_snapshot={},
            )
        )
        db.commit()

    settings = get_settings().model_copy(update={"search_enabled": True})
    monkeypatch.setattr("app.search.agent_documents.get_settings", lambda: settings)
    monkeypatch.setattr("app.mcp_review_batch_creation.get_settings", lambda: settings)
    requests = []

    class SearchBackend:
        def __init__(self, settings):
            pass

        def close(self):
            pass

        def search(self, index, body):
            filters = body["query"]["bool"]["filter"]
            assert {"term": {"tenant_id": tenant_id}} in filters
            assert {"term": {"matter_id": matter_id}} in filters
            requests.append(body)
            selected = next((item["ids"]["values"] for item in filters if "ids" in item), document_ids)
            hits = [
                {
                    "_id": document_id,
                    "_source": {
                        "metadata": {"control_number": f"DOC-{index}", "document_title": f"Agreement {index}"},
                        "original_filename": f"agreement-{index}.pdf",
                    },
                }
                for index, document_id in enumerate(document_ids, 1)
                if document_id in selected
            ]
            return {"hits": {"total": len(hits), "hits": hits}}

    monkeypatch.setattr("app.routers.search.OpenSearchClient", SearchBackend)
    return matter_id, document_ids, requests, tenant


def test_search_preview_confirmation_and_retry_freeze_the_same_batch(
    mcp_client: TestClient, root_token: str, selected_hits, monkeypatch
) -> None:
    client = mcp_client
    matter_id, document_ids, requests, tenant = selected_hits
    results = call_mcp_tool(client, root_token, "search_documents", matter_id=matter_id, query="agreement")[
        "structuredContent"
    ]["results"]
    selected_ids = [results[2]["document_id"], results[0]["document_id"]]
    args = {"matter_id": matter_id, "name": "  Selected   agreements ", "document_ids": selected_ids}
    preview = call_mcp_tool(client, root_token, PREVIEW, **args)["structuredContent"]
    assert preview["name"] == "Selected agreements"
    assert preview["document_count"] == 2
    assert [document["document_id"] for document in preview["documents"]] == selected_ids
    assert [document["control_number"] for document in preview["documents"]] == ["DOC-3", "DOC-1"]
    assert {"ids": {"values": selected_ids}} in requests[-1]["query"]["bool"]["filter"]
    token = preview["preview_token"]
    with TestingSessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ReviewBatch)) == 0

    rejected = call_mcp_tool(client, root_token, CONFIRM, preview_token=token, confirmed=False)
    assert rejected["isError"]
    assert call_mcp_tool(client, root_token, CONFIRM, preview_token=token, confirmed=1)["isError"]
    wrong_token = call_mcp_tool(client, root_token, CONFIRM, preview_token=root_token, confirmed=True)
    assert wrong_token["isError"]
    with pytest.raises(ValueError, match="Invalid or expired token"):
        decode_token(token, "access", get_settings())
    other = login(client, tenant["initial_admin"]["email"], "rbac-administrator-password")
    stolen = call_mcp_tool(client, other, CONFIRM, preview_token=token, confirmed=True)
    assert stolen["isError"] and "belongs to another user" in stolen["content"][0]["text"]

    expired_preview = call_mcp_tool(client, root_token, PREVIEW, **{**args, "name": "Unused preview"})[
        "structuredContent"
    ]
    enqueued = []
    monkeypatch.setattr(
        "app.routers.review_batches.enqueue_review_batch",
        lambda _db, workflow, batch: enqueued.append((workflow, batch)),
    )
    receipt = call_mcp_tool(client, root_token, CONFIRM, preview_token=token, confirmed=True)["structuredContent"]
    assert receipt["status"] == "READY"
    batch_id = receipt["batch_id"]
    assert len(requests) == 3
    assert enqueued == [(f"review-batch:{batch_id}", batch_id)]
    with TestingSessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ReviewBatch)) == 1
        assert [
            str(value)
            for value in db.scalars(
                select(ReviewBatchDocument.matter_document_id)
                .where(ReviewBatchDocument.review_batch_id == UUID(batch_id))
                .order_by(ReviewBatchDocument.sequence_number)
            )
        ] == [document_ids[2], document_ids[0]]
        assert (
            db.scalar(
                select(func.count())
                .select_from(WorkflowRun)
                .where(
                    WorkflowRun.job_id == UUID(batch_id), WorkflowRun.job_type == REVIEW_BATCH_MATERIALIZATION_JOB_TYPE
                )
            )
            == 1
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(AuditRecord)
                .where(AuditRecord.target_id == UUID(batch_id), AuditRecord.action == "review_batch.created")
            )
            == 1
        )

    monkeypatch.setattr("app.mcp_review_batch_creation.utcnow", lambda: utcnow() + timedelta(minutes=20))
    expired = call_mcp_tool(client, root_token, CONFIRM, preview_token=expired_preview["preview_token"], confirmed=True)
    assert expired["isError"] and "preview expired" in expired["content"][0]["text"]
    replayed = call_mcp_tool(client, root_token, CONFIRM, preview_token=token, confirmed=True)
    assert replayed["structuredContent"] == receipt
    assert len(enqueued) == 1


def test_batch_preview_checks_scope_and_revalidates_the_selected_documents(
    mcp_client: TestClient, root_token: str, selected_hits
) -> None:
    client = mcp_client
    matter_id, document_ids, requests, tenant = selected_hits
    source = client.post(
        f"/v1/matters/{matter_id}/review-batches",
        headers=auth(root_token),
        json={"name": "Source", "selection_type": "EXPLICIT_DOCUMENTS", "document_ids": document_ids[:1]},
    )
    assert source.status_code == 202, source.text
    source_batch_id = source.json()["id"]
    name = "Candidate selection"
    missing_from_batch = call_mcp_tool(
        client,
        root_token,
        PREVIEW,
        matter_id=matter_id,
        name=name,
        document_ids=document_ids[1:],
        source_batch_id=source_batch_id,
    )
    assert missing_from_batch["isError"] and "404" in missing_from_batch["content"][0]["text"]
    missing_from_matter = call_mcp_tool(
        client, root_token, PREVIEW, matter_id=matter_id, name=name, document_ids=[str(uuid4())]
    )
    assert missing_from_matter["isError"] and "404" in missing_from_matter["content"][0]["text"]
    assert not requests

    viewer = client.post(
        f"/v1/tenants/{tenant['tenant']['id']}/users",
        headers=auth(root_token),
        json={"email": "batch-viewer@example.com", "display_name": "Reviewer", "password": "reviewer-test-password"},
    )
    assert viewer.status_code == 201, viewer.text
    roles_url = f"/v1/tenants/{tenant['tenant']['id']}"
    roles = {role["key"]: role["id"] for role in client.get(f"{roles_url}/roles", headers=auth(root_token)).json()}
    grant = client.post(
        f"{roles_url}/authorization-grants",
        headers=auth(root_token),
        json={
            "subject": {"type": "USER", "id": viewer.json()["id"]},
            "role_id": roles["REVIEWER"],
            "scope": {"type": "MATTER", "id": matter_id},
        },
    )
    assert grant.status_code == 201, grant.text
    viewer_token = login(client, "batch-viewer@example.com", "reviewer-test-password")
    args = {"matter_id": matter_id, "name": name, "document_ids": document_ids[:1]}
    denied = call_mcp_tool(client, viewer_token, PREVIEW, **args)
    assert denied["isError"] and "Permission required: batch.create" in denied["content"][0]["text"]
    creator_grant = client.post(
        f"{roles_url}/authorization-grants",
        headers=auth(root_token),
        json={
            "subject": {"type": "USER", "id": viewer.json()["id"]},
            "role_id": roles["MATTER_ADMINISTRATOR"],
            "scope": {"type": "MATTER", "id": matter_id},
        },
    )
    assert creator_grant.status_code == 201, creator_grant.text
    prior_preview = call_mcp_tool(client, viewer_token, PREVIEW, **args)["structuredContent"]
    revoked = client.delete(f"{roles_url}/authorization-grants/{creator_grant.json()['id']}", headers=auth(root_token))
    assert revoked.status_code == 204, revoked.text
    denied_confirmation = call_mcp_tool(
        client, viewer_token, CONFIRM, preview_token=prior_preview["preview_token"], confirmed=True
    )
    assert denied_confirmation["isError"]
    assert "Permission required: batch.create" in denied_confirmation["content"][0]["text"]

    preview = call_mcp_tool(client, root_token, PREVIEW, **args, source_batch_id=source_batch_id)["structuredContent"]
    assert preview["source_batch_id"] == source_batch_id
    with TestingSessionLocal() as db:
        db.get(ReviewBatch, UUID(source_batch_id)).status = "ARCHIVED"
        db.commit()
    stale_source = call_mcp_tool(client, root_token, CONFIRM, preview_token=preview["preview_token"], confirmed=True)
    assert stale_source["isError"] and "not ready" in stale_source["content"][0]["text"]

    preview = call_mcp_tool(client, root_token, PREVIEW, **{**args, "document_ids": document_ids[1:]})[
        "structuredContent"
    ]
    with TestingSessionLocal() as db:
        db.delete(db.get(MatterDocument, UUID(document_ids[-1])))
        db.commit()
    stale_document = call_mcp_tool(client, root_token, CONFIRM, preview_token=preview["preview_token"], confirmed=True)
    assert stale_document["isError"] and "404" in stale_document["content"][0]["text"]
    with TestingSessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ReviewBatch)) == 1


def test_duplicate_insert_returns_the_committed_batch(
    mcp_client: TestClient, root_token: str, selected_hits, monkeypatch
) -> None:
    matter_id, document_ids, _, _ = selected_hits
    preview = call_mcp_tool(
        mcp_client, root_token, PREVIEW, matter_id=matter_id, name="Race", document_ids=document_ids
    )["structuredContent"]
    enqueued = []

    def enqueue_once(_db, _workflow_id, batch_id):
        enqueued.append(batch_id)

    def insert_after_competing_confirmation(**kwargs):
        create_review_batch_from_selection(**kwargs)
        return create_review_batch_from_selection(**kwargs)

    monkeypatch.setattr("app.routers.review_batches.enqueue_review_batch", enqueue_once)
    monkeypatch.setattr(
        "app.mcp_review_batch_creation.create_review_batch_from_selection", insert_after_competing_confirmation
    )
    result = call_mcp_tool(mcp_client, root_token, CONFIRM, preview_token=preview["preview_token"], confirmed=True)
    assert enqueued == [result["structuredContent"]["batch_id"]]
    with TestingSessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ReviewBatch)) == 1
