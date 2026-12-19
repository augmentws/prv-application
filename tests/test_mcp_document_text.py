import hashlib
import json
import uuid

import pytest
from conftest import (
    ArtifactTestingSessionLocal,
    TestingSessionLocal,
    call_mcp_tool,
    create_client_tenant,
    memory_storage,
)
from fastapi.testclient import TestClient
from test_authorization import create_matter
from test_review_batches import auth

from app.config import get_settings
from app.models import MatterDocument, MatterDocumentImportJob, User


def test_mcp_reads_verified_text_once_and_respects_batch_membership(
    mcp_client: TestClient,
    root_token: str,
    root_admin: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = mcp_client
    tenant_id = create_client_tenant(client, root_token)
    client_record, matter = create_matter(client, root_token, tenant_id)
    matter_id = matter["id"]
    client_id = client_record["id"]
    headers = auth(root_token)
    monkeypatch.setattr("app.artifact_gateway.ArtifactSessionLocal", ArtifactTestingSessionLocal)
    monkeypatch.setattr("app.artifact_gateway.get_storage", lambda: memory_storage)

    storage = client.post(
        f"/v1/tenants/{tenant_id}/artifact-storage/ensure", headers=headers, json={"tenant_slug": "root"}
    )
    assert storage.status_code == 201, storage.text
    collection = client.post(
        f"/v1/tenants/{tenant_id}/clients/{client_id}/collections", headers=headers, json={"name": "Texts"}
    )
    assert collection.status_code == 201, collection.text
    collection_id = collection.json()["id"]
    custodian = client.post(
        f"/v1/clients/{client_id}/custodians", headers=headers, json={"display_name": "Test Custodian"}
    )
    assert custodian.status_code == 201, custodian.text
    content = "café α\r\nsecond line".encode()
    metadata = {
        "source_item_id": "text-001",
        "record_type": "FILE",
        "original_filename": "agreement.txt",
        "custodian_ids": [custodian.json()["id"]],
    }
    uploaded = client.post(
        f"/v1/collections/{collection_id}/items:upload",
        headers=headers,
        data={"metadata": json.dumps(metadata)},
        files={"file": ("agreement.txt", content, "text/plain; charset=utf-8")},
    )
    assert uploaded.status_code == 201, uploaded.text
    item = uploaded.json()["item"]
    artifact_id = item["native_artifact"]["id"]

    with TestingSessionLocal() as db:
        job = MatterDocumentImportJob(
            matter_id=uuid.UUID(matter_id),
            source_collection_id=uuid.UUID(collection_id),
            selection_type="EXPLICIT",
            selection={},
            selection_summary="Test documents",
            status="COMPLETED",
            workflow_id=f"test:{uuid.uuid4()}",
            created_by_user_id=root_admin.id,
        )
        db.add(job)
        db.flush()
        documents = [
            MatterDocument(
                matter_id=job.matter_id,
                source_collection_id=job.source_collection_id,
                collection_item_id=item_id,
                added_by_import_job_id=job.id,
            )
            for item_id in (uuid.UUID(item["id"]), uuid.uuid4())
        ]
        db.add_all(documents)
        db.commit()
        document_id, outside_document_id = [str(document.id) for document in documents]

    batch = client.post(
        f"/v1/matters/{matter_id}/review-batches",
        headers=headers,
        json={"name": "Text batch", "selection_type": "EXPLICIT_DOCUMENTS", "document_ids": [document_id]},
    )
    assert batch.status_code == 202, batch.text
    assert batch.json()["status"] == "READY", batch.text
    scope = {"matter_id": matter_id, "batch_id": batch.json()["id"]}
    arguments = {**scope, "document_id": document_id}
    full = call_mcp_tool(client, root_token, "read_document_text", **arguments)["structuredContent"]
    assert full["text"] == "café α\nsecond line" and full["truncated"] is False
    assert full["source_artifact_id"] == artifact_id and full["source_role"] == "NATIVE"
    assert full["source_sha256"] == hashlib.sha256(content).hexdigest()

    settings = get_settings()
    limited_settings = settings.model_copy(update={"agent_batch_chat_document_max_characters": 4})
    monkeypatch.setattr("app.document_text.get_settings", lambda: limited_settings)
    limited = call_mcp_tool(client, root_token, "read_document_text", **arguments)["structuredContent"]
    assert limited["text"] == "café" and limited["truncated"] is True
    assert limited["source_artifact_id"] == artifact_id

    out_of_batch = call_mcp_tool(client, root_token, "read_document_text", **scope, document_id=outside_document_id)
    assert out_of_batch["isError"] is True and "not in this review batch" in out_of_batch["content"][0]["text"]
    other_matter = create_matter(client, root_token, create_client_tenant(client, root_token))[1]
    out_of_matter = call_mcp_tool(
        client, root_token, "read_document_text", matter_id=other_matter["id"], document_id=document_id
    )
    assert out_of_matter["isError"] is True and "404" in out_of_matter["content"][0]["text"]

    def unexpected_read(*args, **kwargs):
        raise AssertionError("Oversized source was read")

    oversized_source_settings = settings.model_copy(update={"search_body_text_max_bytes": 1})
    monkeypatch.setattr("app.document_text.get_settings", lambda: oversized_source_settings)
    monkeypatch.setattr("app.document_text.read_text_source", unexpected_read)
    oversized = call_mcp_tool(client, root_token, "read_document_text", **arguments)
    assert oversized["isError"] is True and "413" in oversized["content"][0]["text"]
