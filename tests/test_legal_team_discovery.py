import hashlib
import io
import json
import uuid
from types import SimpleNamespace

from conftest import ArtifactTestingSessionLocal, TestingSessionLocal, memory_storage
from sqlalchemy import select

from app import legal_team_discovery as discovery
from app.artifact_gateway import store_workflow_artifact
from app.matter_entities import create_entity
from app.models import (
    Matter,
    MatterDocument,
    MatterEntity,
    MatterEntityDomain,
    MatterIdentityAnalysis,
    MatterIdentityRecommendationRun,
    SearchIndexGeneration,
    Tenant,
    User,
    WorkflowRun,
)
from app.standard_skills import ensure_standard_assessment_skills
from artifact_service.models import TenantStorage
from artifact_service.workflow_artifact_types import ArtifactType
from tests.test_agents_and_matter_definitions import create_tenant_context
from tests.test_workflow_artifacts import provision_artifact_storage


def test_discovery_requires_domain_review_and_publishes_only_cited_people(client, root_token, root_admin, monkeypatch):
    tenant_id, token, matter_id = create_tenant_context(client, root_token)
    headers = {"Authorization": f"Bearer {token}"}
    actor_id = uuid.UUID(client.get("/v1/auth/me", headers=headers).json()["id"])
    matter_uuid = uuid.UUID(matter_id)
    tenant_uuid = uuid.UUID(tenant_id)
    monkeypatch.setattr("app.artifact_gateway.ArtifactSessionLocal", ArtifactTestingSessionLocal)
    monkeypatch.setattr("app.artifact_gateway.get_storage", lambda: memory_storage)
    monkeypatch.setattr("app.artifact_gateway.get_settings", lambda: SimpleNamespace(artifact_mode="embedded"))
    with ArtifactTestingSessionLocal() as db:
        if db.get(TenantStorage, tenant_uuid) is None:
            provision_artifact_storage(tenant_uuid)

    with TestingSessionLocal() as db:
        analysis = MatterIdentityAnalysis(
            id=uuid.uuid4(),
            tenant_id=tenant_uuid,
            matter_id=matter_uuid,
            created_by_user_id=actor_id,
            status="COMPLETED",
            workflow_id=f"participants:{uuid.uuid4()}",
        )
        inventory = json.dumps(
            {
                "analysis_id": str(analysis.id),
                "domains": [],
                "identities": [
                    {"email_address": "sara.lee@example.com", "display_names": [{"value": "Lee, Sara"}]},
                    {"email_address": "sara_lee@example.com", "display_names": []},
                    {"email_address": "devon.lee@example.com", "display_names": []},
                    {"email_address": "alex.holt@firm.example", "display_names": []},
                ],
            }
        ).encode()
        inventory_artifact, _ = store_workflow_artifact(
            content=io.BytesIO(inventory),
            artifact_type=ArtifactType.IDENTITY_ANALYSIS_RESULT,
            core_scope_kind="MATTER",
            core_scope_id=matter_uuid,
            schema_version=1,
            derivation_key="a" * 64,
            content_hash=hashlib.sha256(inventory).hexdigest(),
            byte_length=len(inventory),
            media_type="application/json",
            producer_kind="CORE",
            producer_run_id=uuid.uuid4(),
            artifact_metadata={},
            lineage=[],
            actor_user_id=actor_id,
            tenant_id=tenant_uuid,
            client_id=db.get(Matter, matter_uuid).client_id,
            filename="identity-inventory.json",
        )
        analysis.result_artifact_id = inventory_artifact.artifact_id
        analysis.result_content_hash = inventory_artifact.content_hash
        document = MatterDocument(
            matter_id=matter_uuid,
            source_collection_id=uuid.uuid4(),
            collection_item_id=uuid.uuid4(),
            added_by_import_job_id=uuid.uuid4(),
        )
        db.add_all(
            [
                analysis,
                document,
                SearchIndexGeneration(
                    matter_id=matter_uuid,
                    generation=1,
                    index_name="legal-test",
                    alias_name="legal-alias",
                    schema_hash="0" * 64,
                    schema_snapshot={},
                    status="ACTIVE",
                ),
            ]
        )
        db.flush()
        analysis_id, document_id = analysis.id, document.id
        ensure_standard_assessment_skills(db, db.get(Tenant, root_admin.tenant_id), db.get(User, root_admin.id))
        db.commit()

    endpoint = f"/v1/matters/{matter_id}/identity-analysis-jobs/{analysis_id}/legal-team-discovery"
    monkeypatch.setattr(discovery, "get_settings", lambda: SimpleNamespace(search_enabled=True))
    monkeypatch.setattr(discovery, "resolve_agent_model", lambda *_: "configured-model")
    assert client.post(endpoint, headers=headers).status_code == 409

    with TestingSessionLocal() as db:
        db.add(
            MatterIdentityRecommendationRun(
                tenant_id=tenant_uuid,
                matter_id=matter_uuid,
                identity_analysis_id=analysis_id,
                created_by_user_id=actor_id,
                status="COMPLETED",
                workflow_id=f"domains:{uuid.uuid4()}",
            )
        )
        db.commit()

    queued = []
    monkeypatch.setattr(
        "app.routers.identity_analysis.enqueue_legal_team_discovery",
        lambda _db, _workflow_id, run_id: queued.append(run_id),
    )
    response = client.post(endpoint, headers=headers)
    assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    assert client.post(endpoint, headers=headers).json()["id"] == run_id
    assert queued == [run_id]

    monkeypatch.setattr(
        discovery,
        "_search_passages",
        lambda _: (
            [
                {
                    "passage_id": "1",
                    "document_id": str(document_id),
                    "document_label": "Legal org chart",
                    "text": "Legal Department\nSara Lee\nSenior Counsel\nDevon Lee\nLegal Specialist",
                }
            ],
            17,
        ),
    )

    async def extract(*_, **kwargs):
        assert len(kwargs["dynamic_input"]["passages"]) == 1
        return {
            "roles": [
                {
                    "passage_id": "1",
                    "name": "Sara Lee",
                    "title": "Senior Counsel",
                    "organization": "",
                    "quote": "Sara Lee\nSenior Counsel",
                },
                {
                    "passage_id": "1",
                    "name": "Devon Lee",
                    "title": "Counsel",
                    "organization": "",
                    "quote": "Devon Lee\nCounsel",
                },
            ]
        }, None

    monkeypatch.setattr(discovery, "execute_skill_run", extract)
    discovery.run_legal_team_discovery(uuid.UUID(run_id), session_factory=TestingSessionLocal)

    status = client.get(endpoint, headers=headers).json()
    assert (status["status"], status["proposed_count"], status["matched_document_count"]) == ("COMPLETED", 1, 17)
    result = client.get(f"{endpoint}/candidates", headers=headers).json()
    assert result["total"] == 1
    assert result["candidates"][0]["document_id"] == str(document_id)
    finding = result["candidates"][0]
    assert finding["mode"] == "legal_team"
    assert finding["confidence"] == "low"
    assert "Several email" in finding["warnings"][0]
    assert "display name" in " ".join(finding["reasons"])
    with TestingSessionLocal() as db:
        run = db.get(WorkflowRun, uuid.UUID(run_id))
        assert run.progress["rejected_role_count"] == 1
        people = db.scalars(select(MatterEntity).where(MatterEntity.matter_id == matter_uuid)).all()
        proposed = next(person for person in people if person.parent_id is None)
        assert (proposed.status, proposed.title) == ("PROPOSED", "Senior Counsel")
        aliases = [person.email for person in people if person.parent_id == proposed.id]
        assert aliases == ["sara_lee@example.com"]
        entity_url = f"/v1/matters/{matter_id}/entities/{proposed.id}"
        version = proposed.lock_version

    assert client.get(entity_url, headers=headers).json()["has_legal_team_evidence"]
    evidence_url = f"{entity_url}/legal-team-evidence"
    assert client.get(evidence_url, headers=headers).json() == finding
    confirmed = client.post(f"{entity_url}/confirm", headers=headers, json={"lock_version": version})
    assert confirmed.json()["status"] == "CONFIRMED"
    changed = client.patch(
        entity_url, headers=headers, json={"lock_version": confirmed.json()["lock_version"], "title": "General Counsel"}
    )
    assert changed.status_code == 200
    assert client.get(evidence_url, headers=headers).json() == finding
    for denied in ("document.view", "entity.view"):
        with monkeypatch.context() as context:
            context.setattr("app.routers.matter_entities.can", lambda db, principal, key, ref, denied=denied: key != denied)
            assert client.get(evidence_url, headers=headers).status_code == 403

    outside_url = f"{endpoint}?mode=outside_counsel"
    assert client.post(outside_url, headers=headers).status_code == 409
    with TestingSessionLocal() as db:
        firm = create_entity(
            db,
            matter=db.get(Matter, matter_uuid),
            entity_type="ORGANIZATION",
            organization_category="LAW_FIRM",
            display_name="Example Firm LLP",
            actor_user_id=actor_id,
        )
        db.add(
            MatterEntityDomain(
                matter_id=matter_uuid,
                entity_id=firm.id,
                domain="firm.example",
                normalized_domain="firm.example",
                created_by_user_id=actor_id,
            )
        )
        db.commit()
        firm_id = firm.id

    def search_outside(run):
        assert run.input_snapshot["firm_domains"] == {
            "firm.example": {"id": str(firm_id), "name": "Example Firm LLP"},
        }
        return (
            [
                {
                    "passage_id": "1",
                    "document_id": str(document_id),
                    "document_label": "Firm correspondence",
                    "firm_addresses": ["alex.holt@firm.example"],
                    "text": "Alex Holt\nPartner\nExample Firm LLP\nDevon Lee\nAttorney",
                }
            ],
            5,
        )

    async def outside_roles(*_, **kwargs):
        assert kwargs["additional_instructions"]
        return {
            "roles": [
                {
                    "passage_id": "1",
                    "name": "Alex Holt",
                    "title": "Partner",
                    "organization": "",
                    "quote": "Alex Holt\nPartner",
                },
                {
                    "passage_id": "1",
                    "name": "Devon Lee",
                    "title": "Attorney",
                    "organization": "",
                    "quote": "Devon Lee\nAttorney",
                },
            ]
        }, None

    monkeypatch.setattr(discovery, "_search_passages", search_outside)
    monkeypatch.setattr(discovery, "execute_skill_run", outside_roles)
    outside = client.post(outside_url, headers=headers)
    assert outside.status_code == 202, outside.text
    outside_id = outside.json()["id"]
    assert outside_id != run_id
    discovery.run_legal_team_discovery(uuid.UUID(outside_id), session_factory=TestingSessionLocal)
    assert client.get(endpoint, headers=headers).json()["id"] == run_id
    assert client.get(outside_url, headers=headers).json()["proposed_count"] == 1
    outside_candidates = client.get(f"{endpoint}/candidates?mode=outside_counsel", headers=headers).json()
    assert [(role["name"], role["organization"]) for role in outside_candidates["candidates"]] == [
        ("Alex Holt", "Example Firm LLP"),
    ]
    with TestingSessionLocal() as db:
        person = db.scalar(select(MatterEntity).where(MatterEntity.normalized_email == "alex.holt@firm.example"))
        assert (person.status, person.organization_id) == ("PROPOSED", firm_id)
        outside_evidence = f"/v1/matters/{matter_id}/entities/{person.id}/legal-team-evidence"
    evidence = client.get(outside_evidence, headers=headers).json()
    assert evidence == outside_candidates["candidates"][0]
    assert evidence["confidence"] == "medium"
    assert evidence["mode"] == "outside_counsel"
    assert "firm.example" in " ".join(evidence["reasons"])
    assert evidence["citations"][0]["quote"] == "Alex Holt\nPartner"
    assert client.get(f"/v1/matters/{matter_id}/entities/{firm_id}/legal-team-evidence", headers=headers).status_code == 404


def test_firm_addresses_require_an_exact_domain_in_an_envelope_field():
    assert discovery._firm_addresses(
        {
            "email_from": "Alex Holt <Alex.Holt@firm.example>",
            "email_to": ["devon@firm.example.test", "other@unrelated.example"],
            "email_cc": ["Bob <Bob@firm.example>"],
            "email_subject": "Mention someone@firm.example",
        },
        {"firm.example": {}},
    ) == ["alex.holt@firm.example", "bob@firm.example"]


def test_role_matching_leaves_cross_organization_name_collision_unresolved():
    person = {"name": "Alex Smith", "title": "Senior Counsel", "organization": "First Company"}
    inventory = {
        "identities": [
            {"email_address": "alex.smith@first.example", "display_names": []},
            {"email_address": "alex.smith@second.example", "display_names": []},
        ]
    }
    assert discovery._match_roles([person], inventory, {})[0]["emails"] == []
    resolved = discovery._match_roles(
        [person],
        inventory,
        {
            "first.example": {"id": "first", "name": "First Company"},
        },
    )[0]
    assert resolved["emails"] == ["alex.smith@first.example"]
    assert resolved["organization_id"] == "first"


def test_explicit_roster_role_pairs_keep_source_punctuation_and_support_titles():
    passage = {
        "document_id": "org-chart",
        "document_label": "Legal department",
        "text": (
            "Legal Department\nSheila Tweed\nVP & AGC\nCarol St. Clair\nAsst. Gen’l Counsel\n"
            "Mark Greenberg (1)\nSenior Counsel\nSusan Bailey\nSr. Legal Specialist\n"
            "Notes mention an outside lawyer."
        ),
    }
    roles = discovery._roster_roles([passage])
    assert [(role["name"], role["title"]) for role in roles] == [
        ("Sheila Tweed", "VP & AGC"),
        ("Carol St. Clair", "Asst. Gen’l Counsel"),
        ("Mark Greenberg", "Senior Counsel"),
        ("Susan Bailey", "Sr. Legal Specialist"),
    ]
    assert roles[2]["quote"] == "Mark Greenberg (1)\nSenior Counsel"
    assert discovery._roster_roles([{**passage, "text": "Abstract\nGeneral Counsel\nDiscussion"}]) == []


def test_corroboration_counts_distinct_documents_and_keeps_conflicts_separate():
    inventory = {"identities": [{"email_address": "alex.holt@firm.example", "display_names": []}]}
    domains = {"firm.example": {"id": "firm", "name": "Example Firm"}}
    first = {
        "name": "Alex Holt", "title": "Partner", "organization": "Example Firm",
        "quote": "Alex Holt, Partner", "document_id": "doc1", "document_label": "Roster",
    }
    second = {**first, "document_id": "doc2", "document_label": "Signature", "organization": ""}
    for outside in (False, True):
        participants = {doc: {"alex.holt@firm.example"} for doc in ("doc1", "doc2")} if outside else None
        roles = discovery._match_roles(
            [first, first, second], inventory, domains, source_firm_addresses=participants
        )
        discovery._explain_candidates(roles, "outside_counsel" if outside else "legal_team")
        assert len(roles) == 1
        assert roles[0]["document_count"] == 2
        assert roles[0]["confidence"] == "high"
        assert [source["document_id"] for source in roles[0]["citations"]] == ["doc1", "doc2"]
        assert not roles[0]["warnings"]

    conflict = {
        **first, "document_id": "doc3", "organization": "Another Firm",
        "title": "Associate", "quote": "Alex Holt, Associate",
    }
    roles = discovery._match_roles([first, second, conflict], inventory, domains)
    discovery._explain_candidates(roles, "legal_team")
    assert len(roles) == 2
    assert roles[0]["confidence"] == "low"
    assert roles[0]["other_roles"][0]["document_id"] == "doc3"
    assert "different title" in " ".join(roles[0]["warnings"])
    assert "another organization" in " ".join(roles[0]["warnings"])


def test_legacy_result_explained_without_inventing_corroboration(monkeypatch):
    run = SimpleNamespace(id=uuid.uuid4(), input_snapshot={}, tenant_id=uuid.uuid4(), client_id=uuid.uuid4())
    old = {
        "name": "Alex Holt", "title": "Partner", "organization": "Firm", "emails": ["alex@firm.example"],
        "quote": "Alex Holt, Partner", "document_id": str(uuid.uuid4()), "document_label": "Signature",
    }

    def copy_legacy(**kwargs):
        kwargs["destination"].write(json.dumps({
            "kind": discovery.RESULT_KIND, "run_id": str(run.id), "mode": "outside_counsel", "candidates": [old],
        }).encode())

    monkeypatch.setattr(discovery, "copy_workflow_artifact_content", copy_legacy)
    result = discovery.load_legal_team_result(run, uuid.uuid4(), uuid.uuid4())
    candidate = result["candidates"][0]
    assert candidate["confidence"] == "medium"
    assert candidate["citations"][0]["quote"] == old["quote"]
    assert "earlier run" in " ".join(candidate["reasons"])
