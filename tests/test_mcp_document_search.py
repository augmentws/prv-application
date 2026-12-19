import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from conftest import TestingSessionLocal, call_mcp_tool, create_client_tenant
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_review_batches import add_documents, auth, create_matter

from app.config import get_settings
from app.models import Client, Matter, ReviewBatch, SearchIndexGeneration, User


def test_mcp_document_search_applies_core_scope_and_returns_bounded_excerpts(
    mcp_client: TestClient,
    root_token: str,
    root_admin: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = mcp_client
    tenant_id = create_client_tenant(client, root_token)
    matter_id = create_matter(client, root_token, tenant_id)
    document_id = add_documents(matter_id, root_admin.id, count=1)[0]
    batch = client.post(
        f"/v1/matters/{matter_id}/review-batches",
        headers=auth(root_token),
        json={"name": "Searchable batch", "selection_type": "ALL_MATTER"},
    )
    assert batch.status_code == 202, batch.text
    batch_id = batch.json()["id"]
    alias = f"test-{matter_id}"
    with TestingSessionLocal() as db:
        assert db.scalar(
            select(Client.tenant_id)
            .join(Matter, Matter.client_id == Client.id)
            .where(Matter.id == uuid.UUID(matter_id))
        ) == uuid.UUID(tenant_id)
        db.get(ReviewBatch, uuid.UUID(batch_id)).search_status = "READY"
        db.add(
            SearchIndexGeneration(
                matter_id=uuid.UUID(matter_id),
                generation=1,
                index_name=f"{alias}-v1",
                alias_name=alias,
                schema_hash="a" * 64,
                status="ACTIVE",
                document_count=3,
                schema_snapshot={},
                activated_at=datetime.now(timezone.utc),
            )
        )
        db.commit()

    requests = []
    timed_out = False

    class SearchBackend:
        def __init__(self, settings):
            pass

        def close(self):
            pass

        def search(self, index, body):
            requests.append((index, body))
            hit = {
                "_id": document_id,
                "_score": 2.5,
                "_source": {
                    "metadata": {"control_number": "DOC-001", "document_title": "Renewal agreement"},
                    "original_filename": "contract.pdf",
                    "body_text": "raw document body",
                    "batch_coding": [{"value": "unrelated coding"}],
                },
                "highlight": {"body_text": ["<mark>Renewal</mark> notice " + "x" * 700]},
            }
            if "nested" in body["query"]:
                hit["inner_hits"] = {
                    "chunks": {
                        "hits": {
                            "hits": [
                                {
                                    "_source": {
                                        "chunk_id": "matched-chunk",
                                        "ordinal": 1,
                                        "char_start": 2,
                                        "char_end": 29,
                                        "text": "The agreement was extended.",
                                    }
                                }
                            ]
                        }
                    }
                }
            return {"timed_out": timed_out, "hits": {"total": {"value": 3}, "hits": [hit]}}

    settings = get_settings().model_copy(update={"search_enabled": True})
    monkeypatch.setattr("app.search.agent_documents.get_settings", lambda: settings)
    monkeypatch.setattr("app.routers.search.OpenSearchClient", SearchBackend)
    monkeypatch.setattr(
        "app.routers.search.get_query_embedding_gateway",
        lambda: SimpleNamespace(embed=lambda *_: SimpleNamespace(embeddings=[[0.1, 0.2]])),
    )

    matter = call_mcp_tool(
        client,
        root_token,
        "search_documents",
        matter_id=matter_id,
        query=" renewal ",
        limit=1,
        filters=[{"field": "key_document", "operator": "EQ", "value": True}],
    )["structuredContent"]
    index, request = requests[-1]
    assert index == alias
    assert request["size"] == 1 and request["from"] == 0
    assert request["query"]["bool"]["must"][0]["simple_query_string"]["query"] == "renewal"
    assert request["query"]["bool"]["filter"] == [
        {"term": {"tenant_id": tenant_id}},
        {"term": {"matter_id": matter_id}},
        {"term": {"metadata.key_document": True}},
    ]
    assert set(request["_source"]["includes"]) == {
        "metadata.control_number",
        "metadata.document_title",
        "original_filename",
        "email_subject",
    }
    assert matter["batch_id"] is None
    assert matter["total"] == 3 and matter["next_offset"] == 1
    [hit] = matter["results"]
    assert hit["document_id"] == document_id and hit["control_number"] == "DOC-001"
    assert hit["excerpt_field"] == "body_text" and hit["excerpt"].startswith("Renewal notice")
    assert len(hit["excerpt"]) == 600
    assert "raw document body" not in str(matter) and "unrelated coding" not in str(matter)

    semantic = call_mcp_tool(
        client,
        root_token,
        "search_documents",
        matter_id=matter_id,
        batch_id=batch_id,
        query="extensions",
        search_mode="SEMANTIC",
        offset=matter["next_offset"],
        limit=1,
    )["structuredContent"]
    _, request = requests[-1]
    assert request["from"] == 1
    assert request["query"]["nested"]["query"]["knn"]["chunks.embedding"]["filter"]["bool"]["filter"] == [
        {"term": {"tenant_id": tenant_id}},
        {"term": {"matter_id": matter_id}},
        {"term": {"batch_ids": batch_id}},
    ]
    assert semantic["batch_id"] == batch_id and semantic["next_offset"] == 2
    assert semantic["results"][0]["passage_id"] == "matched-chunk"

    timed_out = True
    partial = call_mcp_tool(client, root_token, "search_documents", matter_id=matter_id, query="renewal")[
        "structuredContent"
    ]
    assert partial["timed_out"] and partial["next_offset"] is None

    before = len(requests)
    foreign_matter_id = create_matter(client, root_token, create_client_tenant(client, root_token))
    mismatched = call_mcp_tool(
        client, root_token, "search_documents", matter_id=foreign_matter_id, batch_id=batch_id, query="renewal"
    )
    assert mismatched["isError"] is True and "404" in mismatched["content"][0]["text"]
    invalid = call_mcp_tool(client, root_token, "search_documents", matter_id=matter_id, query="renewal", limit=26)
    assert invalid["isError"] is True
    assert len(requests) == before
