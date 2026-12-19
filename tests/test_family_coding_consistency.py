import uuid

import pytest
from conftest import TestingSessionLocal, call_mcp_tool, create_client_tenant
from fastapi.testclient import TestClient
from mcp.types import CLIENT_CAPABILITIES_META_KEY, PROTOCOL_VERSION_META_KEY
from sqlalchemy import select
from test_authorization import create_matter as create_rbac_matter
from test_authorization import create_tenant, login
from test_review_batches import add_documents, auth, create_matter

from app.artifact_gateway import CollectionItemGroupingSnapshot
from app.models import MatterDocument, MetadataDefinition, MetadataGroupField, User


def test_family_coding_preview_pins_coding_and_scopes_family_members(
    mcp_client: TestClient,
    root_token: str,
    root_admin: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = mcp_client
    matter_id = create_matter(client, root_token, create_client_tenant(client, root_token))
    document_ids = add_documents(matter_id, root_admin.id, count=6)
    with TestingSessionLocal() as db:
        definition_id, group_id = db.execute(
            select(MetadataDefinition.id, MetadataGroupField.metadata_group_id)
            .join(MetadataGroupField, MetadataGroupField.metadata_definition_id == MetadataDefinition.id)
            .where(MetadataDefinition.matter_id == uuid.UUID(matter_id), MetadataDefinition.key == "key_document")
        ).one()
        documents = [db.get(MatterDocument, uuid.UUID(document_id)) for document_id in document_ids]
        item_ids = [document.collection_item_id for document in documents]
        collection_id = documents[0].source_collection_id
        documents[3].source_collection_id = uuid.uuid4()
        db.commit()

    family_id = uuid.uuid4()

    def grouping_snapshots(*, item_ids: list[uuid.UUID], **kwargs):
        assert set(item_ids) == set(expected_item_ids)
        assert kwargs["actor_user_id"] == root_admin.id
        return {
            item: CollectionItemGroupingSnapshot(item, family_id if i < 4 else None, "EMAIL", None)
            for i, item in enumerate(expected_item_ids[:5])
        }

    expected_item_ids = item_ids
    monkeypatch.setattr("app.family_coding_consistency.get_collection_item_grouping_snapshots", grouping_snapshots)
    headers = auth(root_token)
    base = f"/v1/matters/{matter_id}/review-batches"
    created = client.post(
        base,
        headers=headers,
        json={"name": "All documents", "selection_type": "ALL_MATTER", "coding_group_ids": [str(group_id)]},
    )
    assert created.status_code == 202, created.text
    coding_path = f"{base}/{created.json()['id']}/reviewer-coding"
    coding = client.post(coding_path, headers=headers)
    assert coding.status_code == 200, coding.text

    def code(document_id: str, value: bool) -> None:
        response = client.put(
            f"{coding_path}/documents/{document_id}/values",
            headers=headers,
            json={
                "matter_document_id": document_id,
                "fields": [{"metadata_definition_id": str(definition_id), "values": [value]}],
            },
        )
        assert response.status_code == 200, response.text

    code(document_ids[0], True)
    code(document_ids[1], False)
    code(document_ids[3], False)
    code(document_ids[1], True)

    preview_path = f"{coding_path}/family-consistency"
    params = {"metadata_definition_id": str(definition_id)}
    historical = client.get(preview_path, params={**params, "reviewer_revision": 3}, headers=headers)
    assert historical.status_code == 200, historical.text
    result = historical.json()
    assert result["reviewer_revision"] == 3
    assert result["reviewer_coding_id"] == coding.json()["id"]
    assert result["document_count"] == 6
    assert result["missing_family_data_count"] == 1
    assert result["no_family_count"] == 1
    assert result["comparable_family_count"] == 1
    assert len(result["conflicts"]) == 1
    conflict = result["conflicts"][0]
    assert conflict["collection_id"] == str(collection_id)
    assert conflict["family_id"] == str(family_id)
    assert conflict["uncoded_document_count"] == 1
    assert {row["document_id"]: row["value"] for row in conflict["coded_documents"]} == {
        document_ids[0]: True,
        document_ids[1]: False,
    }

    current = client.get(preview_path, params=params, headers=headers)
    assert current.status_code == 200, current.text
    assert current.json()["reviewer_revision"] == 4
    assert current.json()["conflicts"] == []
    future = client.get(preview_path, params={**params, "reviewer_revision": 5}, headers=headers)
    assert future.status_code == 422, future.text

    other_tenant_id = create_client_tenant(client, root_token)
    tenant = client.get(f"/v1/tenants/{other_tenant_id}", headers=headers)
    assert tenant.status_code == 200, tenant.text
    other_login = client.post(
        "/v1/auth/login",
        json={"email": f"{tenant.json()['slug']}@example.com", "password": "client-tenant-password-123"},
    )
    assert other_login.status_code == 200, other_login.text
    other_token = other_login.json()["access_token"]
    forbidden = client.get(preview_path, params=params, headers=auth(other_token))
    assert forbidden.status_code == 403, forbidden.text

    mcp_headers = {**headers, "Accept": "application/json, text/event-stream"}
    initialized = client.post(
        "/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
        },
    )
    assert initialized.status_code == 200, initialized.text
    initialize_result = initialized.json()["result"]
    assert "tools" in initialize_result["capabilities"]
    assert "Mcp-Session-Id" not in initialized.headers
    mcp_headers["Mcp-Protocol-Version"] = initialize_result["protocolVersion"]
    acknowledged = client.post(
        "/mcp", headers=mcp_headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert acknowledged.status_code == 202 and not acknowledged.content

    list_request = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    listed = client.post("/mcp", headers=mcp_headers, json=list_request)
    assert listed.status_code == 200, listed.text
    tools = {tool["name"]: tool for tool in listed.json()["result"]["tools"]}
    assert set(tools) == {
        "list_review_matters",
        "list_review_batches",
        "get_review_batch_coding_context",
        "search_documents",
        "preview_review_batch_creation",
        "confirm_review_batch_creation",
        "read_document_text",
        "list_analysis_tasks",
        "start_analysis_task_run",
        "list_analysis_task_runs",
        "get_question_answering_result",
        "preview_family_coding_consistency",
    }
    launch = tools.pop("start_analysis_task_run")
    assert not launch["annotations"]["readOnlyHint"]
    assert launch["annotations"]["idempotentHint"]
    assert "idempotency_key" in launch["inputSchema"]["required"]
    confirm = tools.pop("confirm_review_batch_creation")
    assert not confirm["annotations"]["readOnlyHint"]
    assert confirm["annotations"]["idempotentHint"]
    assert confirm["inputSchema"]["properties"]["confirmed"]["const"] is True
    assert all(tool["annotations"]["readOnlyHint"] for tool in tools.values())
    assert listed.headers["cache-control"] == "no-store"

    discovered_matters = call_mcp_tool(client, root_token, "list_review_matters", name_contains="Batch")
    [selected_matter] = discovered_matters["structuredContent"]["matters"]
    assert selected_matter["matter_id"] == matter_id
    assert call_mcp_tool(client, other_token, "list_review_matters")["structuredContent"]["matters"] == []
    discovered_batches = call_mcp_tool(
        client, root_token, "list_review_batches", matter_id=selected_matter["matter_id"]
    )
    [selected_batch] = discovered_batches["structuredContent"]["batches"]
    assert selected_batch["id"] == created.json()["id"]
    coding_context = call_mcp_tool(
        client, root_token, "get_review_batch_coding_context", matter_id=matter_id, batch_id=selected_batch["id"]
    )["structuredContent"]
    assert coding_context["reviewer_revision"] == 4
    selected_field = next(
        field for field in coding_context["fields"] if field["metadata_definition_id"] == str(definition_id)
    )
    assert selected_field["type"] == "BOOLEAN"

    arguments = {
        "matter_id": coding_context["matter_id"],
        "batch_id": coding_context["batch"]["id"],
        "metadata_definition_id": selected_field["metadata_definition_id"],
        "reviewer_revision": 3,
    }
    tool = tools["preview_family_coding_consistency"]
    call_request = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": tool["name"], "arguments": arguments},
    }
    called = client.post("/mcp", headers=mcp_headers, json=call_request)
    assert called.status_code == 200, called.text
    assert called.json()["result"]["structuredContent"] == result

    modern_version = "2026-07-28"
    modern = client.post(
        "/mcp",
        headers={
            **mcp_headers,
            "Mcp-Protocol-Version": modern_version,
            "Mcp-Method": "tools/call",
            "Mcp-Name": tool["name"],
        },
        json={
            **call_request,
            "params": {
                **call_request["params"],
                "_meta": {PROTOCOL_VERSION_META_KEY: modern_version, CLIENT_CAPABILITIES_META_KEY: {}},
            },
        },
    )
    assert modern.status_code == 200, modern.text
    assert modern.json()["result"]["structuredContent"] == result

    denied = client.post("/mcp", headers={**mcp_headers, **auth(other_token)}, json=call_request)
    assert denied.json()["result"]["isError"] is True
    assert "structuredContent" not in denied.json()["result"]
    invalid = client.post(
        "/mcp",
        headers=mcp_headers,
        json={**call_request, "params": {"name": tool["name"], "arguments": {**arguments, "reviewer_revision": -1}}},
    )
    assert invalid.json()["result"]["isError"] is True
    assert client.post("/mcp", json=list_request).status_code == 401
    assert (
        client.post("/mcp", headers={**mcp_headers, "Origin": "https://other.example"}, json=list_request).status_code
        == 403
    )
    assert client.post("/mcp", headers={**mcp_headers, "Host": "other.example"}, json=list_request).status_code == 421
    too_large = client.post("/mcp", headers=mcp_headers, json={**list_request, "params": {"cursor": "x" * 16_384}})
    assert too_large.status_code == 413
    assert client.get("/mcp", headers=mcp_headers).status_code == 405
    assert client.post("/v1/auth/logout", headers=headers).status_code == 204
    assert client.post("/mcp", headers=mcp_headers, json=call_request).status_code == 401


def test_mcp_is_disabled_by_default(client: TestClient, root_token: str) -> None:
    response = client.post(
        "/mcp",
        headers={**auth(root_token), "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert response.status_code == 404


def test_mcp_context_discovery_filters_matter_grants_and_batch_assignments(
    mcp_client: TestClient, root_token: str, root_admin: User
) -> None:
    client = mcp_client
    tenant = create_tenant(client, root_token, slug="mcp-discovery")
    tenant_id = tenant["tenant"]["id"]
    client_record, matter = create_rbac_matter(client, root_token, tenant_id)
    matter_id = matter["id"]
    headers = auth(root_token)
    hidden = client.post(f"/v1/clients/{client_record['id']}/matters", headers=headers, json={"name": "Hidden Matter"})
    assert hidden.status_code == 201, hidden.text
    password = "long-enough-reviewer-password"
    reviewer = client.post(
        f"/v1/tenants/{tenant_id}/users",
        headers=headers,
        json={"email": "mcp-reviewer@example.com", "display_name": "Scoped Reviewer", "password": password},
    )
    assert reviewer.status_code == 201, reviewer.text
    roles = client.get(f"/v1/tenants/{tenant_id}/roles", headers=headers).json()
    reviewer_role = next(role for role in roles if role["key"] == "REVIEWER")
    grant = client.post(
        f"/v1/tenants/{tenant_id}/authorization-grants",
        headers=headers,
        json={
            "subject": {"type": "USER", "id": reviewer.json()["id"]},
            "role_id": reviewer_role["id"],
            "scope": {"type": "MATTER", "id": matter_id},
        },
    )
    assert grant.status_code == 201, grant.text
    token = login(client, "mcp-reviewer@example.com", password)
    document_ids = add_documents(matter_id, root_admin.id, count=1)
    batches = {}
    for name in ("Visible one", "Visible two", "Private assignment"):
        body = {"name": name, "selection_type": "ALL_MATTER"}
        if name == "Private assignment":
            body["assigned_user_id"] = tenant["initial_admin"]["id"]
        created = client.post(f"/v1/matters/{matter_id}/review-batches", json=body, headers=headers)
        assert created.status_code == 202, created.text
        batches[name] = created.json()["id"]

    matters = call_mcp_tool(client, token, "list_review_matters")["structuredContent"]["matters"]
    assert [result["matter_id"] for result in matters] == [matter_id]
    denied = call_mcp_tool(client, token, "list_review_batches", matter_id=hidden.json()["id"])
    assert denied["isError"] is True
    first = call_mcp_tool(client, token, "list_review_batches", matter_id=matter_id, limit=1)["structuredContent"]
    assert len(first["batches"]) == 1
    after_id = first["next_after_id"]
    assert after_id == first["batches"][0]["id"]
    second = call_mcp_tool(client, token, "list_review_batches", matter_id=matter_id, limit=1, after_id=after_id)[
        "structuredContent"
    ]
    assert len(second["batches"]) == 1
    assert second["next_after_id"] is None
    assert {first["batches"][0]["id"], second["batches"][0]["id"]} == {batches["Visible one"], batches["Visible two"]}
    result = call_mcp_tool(
        client, token, "get_review_batch_coding_context", matter_id=matter_id, batch_id=batches["Visible one"]
    )["structuredContent"]
    assert result["reviewer_revision"] is None
    private = call_mcp_tool(
        client, token, "get_review_batch_coding_context", matter_id=matter_id, batch_id=batches["Private assignment"]
    )
    assert private["isError"] is True
    assert "structuredContent" not in private
    denied_search = call_mcp_tool(
        client, token, "search_documents", matter_id=matter_id, batch_id=batches["Private assignment"], query="price"
    )
    assert denied_search["isError"] is True
    assert "assigned to another user" in denied_search["content"][0]["text"]
    denied_text = call_mcp_tool(
        client,
        token,
        "read_document_text",
        matter_id=matter_id,
        batch_id=batches["Private assignment"],
        document_id=document_ids[0],
    )
    assert denied_text["isError"] is True
    assert "assigned to another user" in denied_text["content"][0]["text"]
