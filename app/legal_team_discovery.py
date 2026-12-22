"""Cited legal-role discovery after matter participant and domain analysis."""

import asyncio
import io
import json
import re
import unicodedata
import uuid
from collections import defaultdict
from contextlib import closing
from itertools import pairwise
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.agent_models import resolve_agent_model
from app.artifact_gateway import (
    copy_workflow_artifact_content,
    find_workflow_artifact_reference,
    store_workflow_artifact,
)
from app.audit import record_audit
from app.authorization import ResourceRef, user_can
from app.config import get_settings
from app.identity_analysis import canonical_hash
from app.identity_domain_recommendations import _read_inventory
from app.matter_entities import MatterEntityConflict, add_variant, create_entity, extract_metadata_emails
from app.model_execution import ModelExecutionError
from app.models import (
    Matter,
    MatterDocument,
    MatterEntity,
    MatterEntityDomain,
    MatterIdentityAnalysis,
    MatterIdentityRecommendationRun,
    SearchIndexGeneration,
    SkillDefinitionVersion,
    User,
    WorkflowRun,
    WorkflowStepRun,
    utcnow,
)
from app.search.client import OpenSearchClient
from app.skill_execution import execute_skill_run
from app.workflow_specs import LEGAL_TEAM_DISCOVERY_SPEC, binding_snapshot, resolve_workflow_skill_bindings
from artifact_service.schemas import WorkflowArtifactLineageInput
from artifact_service.workflow_artifact_types import ArtifactType

ROLE_KEY = "legal_role_extraction"
RESULT_KIND = "LEGAL_TEAM_DISCOVERY"
DiscoveryMode = Literal["legal_team", "outside_counsel"]
QUERY_GROUPS = (
    ("legal department roster", ("legal department", "legal org", "legal group", "legal team"), 20),
    (
        "counsel title",
        ("general counsel", "senior counsel", "chief legal officer", "in-house counsel", "staff attorney"),
        24,
    ),
    ("legal support title", ("paralegal", "legal specialist", "legal assistant", "legal secretary"), 12),
)
OUTSIDE_COUNSEL_QUERY_GROUPS = (
    ("lawyer titles and signatures", ("attorney", "partner", "associate attorney", "esq", "solicitor"), 28),
    ("counsel references", ("outside counsel", "counsel for", "law firm", "legal advice"), 16),
    (
        "engagement and retention",
        ("letter of engagement", "engagement letter", "retained counsel", "legal services"),
        12,
    ),
)
PARTICIPANT_FIELDS = ("email_from", "email_to", "email_cc", "email_bcc")
PASSAGE_BATCH_SIZE = 4
_ROSTER_TITLE = re.compile(
    r"(?:(?:VP|EVP|SVP|MD|Managing Director)\s*(?:&|and)\s*)?"
    r"(?:A?GC|(?:Asst\.?|Assistant|Assoc\.?|Associate|Deputy|Acting)\s+(?:Gen[’']l|General)\s+Counsel"
    r"|(?:(?:General|Senior|Staff|Corporate|Legal|In[- ]House|Chief)\s+)?(?:Counsel|Attorney)"
    r"|(?:Sr\.?\s+|Senior\s+)?(?:Legal Specialist|Legal Assistant|Paralegal)|Legal Secretary)",
    re.IGNORECASE,
)
_ROSTER_NAME = re.compile(
    r"[^\W\d_]+(?:[.’'\-][^\W\d_]+)*\.?"
    r"(?:\s+[^\W\d_]+(?:[.’'\-][^\W\d_]+)*\.?){1,5}"
    r"(?:,\s*(?:Jr|Sr|II|III|IV)\.?)?",
)
_LEGAL_SUPPORT_TITLE = re.compile(r"\b(?:paralegal|legal (?:assistant|secretary|specialist))\b", re.IGNORECASE)


class LegalTeamDiscoveryError(ValueError):
    pass


class LegalSearchPassage(TypedDict):
    passage_id: str
    document_id: str
    document_label: str
    query_group: str
    text: str
    firm_addresses: NotRequired[list[str]]


def latest_legal_team_run(
    db: Session,
    matter_id: uuid.UUID,
    analysis_id: uuid.UUID,
    mode: DiscoveryMode = "legal_team",
) -> WorkflowRun | None:
    saved_mode = WorkflowRun.input_snapshot["mode"].as_string()
    return db.scalar(
        select(WorkflowRun)
        .where(
            WorkflowRun.matter_id == matter_id,
            WorkflowRun.workflow_key == LEGAL_TEAM_DISCOVERY_SPEC.key,
            WorkflowRun.input_snapshot["identity_analysis_id"].as_string() == str(analysis_id),
            func.coalesce(saved_mode, "legal_team") == mode,
        )
        .order_by(WorkflowRun.created_at.desc(), WorkflowRun.id.desc())
        .limit(1)
    )


def create_legal_team_run(
    db: Session,
    matter: Matter,
    analysis: MatterIdentityAnalysis,
    actor_id: uuid.UUID,
    *,
    mode: DiscoveryMode = "legal_team",
) -> tuple[WorkflowRun, bool]:
    db.execute(select(MatterIdentityAnalysis.id).where(MatterIdentityAnalysis.id == analysis.id).with_for_update())
    latest = latest_legal_team_run(db, matter.id, analysis.id, mode)
    if latest is not None and latest.status in {"QUEUED", "RUNNING"}:
        return latest, False
    domain_run = db.scalar(
        select(MatterIdentityRecommendationRun)
        .where(
            MatterIdentityRecommendationRun.matter_id == matter.id,
            MatterIdentityRecommendationRun.identity_analysis_id == analysis.id,
            MatterIdentityRecommendationRun.status == "COMPLETED",
        )
        .order_by(MatterIdentityRecommendationRun.created_at.desc())
        .limit(1)
    )
    if analysis.status != "COMPLETED" or not analysis.result_artifact_id or not domain_run:
        raise LegalTeamDiscoveryError("Complete participant analysis and organization domain review first.")
    firm_domains = None
    if mode == "outside_counsel":
        firm_domains = {
            domain.normalized_domain: {"id": str(firm.id), "name": firm.display_name or ""}
            for domain, firm in db.execute(
                select(MatterEntityDomain, MatterEntity)
                .join(MatterEntity, MatterEntity.id == MatterEntityDomain.entity_id)
                .where(
                    MatterEntity.matter_id == matter.id,
                    MatterEntity.status == "CONFIRMED",
                    MatterEntity.organization_category == "LAW_FIRM",
                )
                .order_by(MatterEntityDomain.normalized_domain)
            )
        }
        if not firm_domains:
            raise LegalTeamDiscoveryError(
                "Confirm a law firm with an email domain before starting outside counsel discovery."
            )
    index_name = db.scalar(
        select(SearchIndexGeneration.index_name).where(
            SearchIndexGeneration.matter_id == matter.id,
            SearchIndexGeneration.status == "ACTIVE",
        )
    )
    if not get_settings().search_enabled or not index_name:
        raise LegalTeamDiscoveryError("The matter search index must be ready.")
    bindings = resolve_workflow_skill_bindings(
        db,
        workflow_key=LEGAL_TEAM_DISCOVERY_SPEC.key,
        tenant_id=analysis.tenant_id,
    )
    skill_version = bindings[ROLE_KEY][2]
    run_id = uuid.uuid4()
    run = WorkflowRun(
        id=run_id,
        workflow_key=LEGAL_TEAM_DISCOVERY_SPEC.key,
        code_version=LEGAL_TEAM_DISCOVERY_SPEC.code_version,
        dbos_workflow_id=f"legal-team-discovery:{run_id}",
        tenant_id=analysis.tenant_id,
        client_id=matter.client_id,
        matter_id=matter.id,
        initiated_by_user_id=actor_id,
        status="QUEUED",
        current_stage="QUEUED",
        input_snapshot={
            "identity_analysis_id": str(analysis.id),
            "identity_artifact_id": str(analysis.result_artifact_id),
            "identity_artifact_hash": analysis.result_content_hash,
            "domain_run_id": str(domain_run.id),
            "index_name": index_name,
            "mode": mode,
            "firm_domains": firm_domains,
        },
        binding_snapshot=binding_snapshot(bindings),
        configuration_snapshot={
            "skill_version_id": str(skill_version.id),
            "model": str(resolve_agent_model(skill_version.model_key, get_settings())),
        },
        progress={},
    )
    db.add(run)
    db.flush()
    db.add(WorkflowStepRun(workflow_run_id=run.id, role_key=ROLE_KEY, ordinal=1, status="QUEUED"))
    record_audit(
        db,
        tenant_id=run.tenant_id,
        actor_user_id=actor_id,
        action="legal_team_discovery.requested",
        target_type="workflow_run",
        target_id=run.id,
        details={"matter_id": str(matter.id), "identity_analysis_id": str(analysis.id), "mode": mode},
    )
    return run, True


def _query_phrases(phrases: tuple[str, ...]) -> list[dict[str, Any]]:
    return [
        {
            "multi_match": {
                "query": phrase,
                "type": "phrase",
                "fields": ["original_filename^4", "email_subject^3", "body_text", "email_from"],
            }
        }
        for phrase in phrases
    ]


def _search_passages(run: WorkflowRun) -> tuple[list[LegalSearchPassage], int]:
    with closing(OpenSearchClient(get_settings())) as client:
        return _query_passages(client, run)


def _query_passages(client: OpenSearchClient, run: WorkflowRun) -> tuple[list[LegalSearchPassage], int]:
    filters = [{"term": {"matter_id": str(run.matter_id)}}, {"term": {"tenant_id": str(run.tenant_id)}}]
    firms = run.input_snapshot.get("firm_domains")
    query_groups = OUTSIDE_COUNSEL_QUERY_GROUPS if firms else QUERY_GROUPS
    fields = ["document_id", "original_filename", "email_subject", "email_from", "email_sent_at"]
    if firms:
        filters.append(
            {
                "bool": {
                    "minimum_should_match": 1,
                    "should": [
                        {"multi_match": {"query": domain, "type": "phrase", "fields": list(PARTICIPANT_FIELDS)}}
                        for domain in firms
                    ],
                }
            }
        )
        fields.extend(PARTICIPANT_FIELDS[1:])
    index_name = run.input_snapshot["index_name"]
    count = client.search(
        index_name,
        {
            "size": 0,
            "track_total_hits": True,
            "query": {
                "bool": {
                    "filter": filters,
                    "minimum_should_match": 1,
                    "should": _query_phrases(tuple(p for _, phrases, _ in query_groups for p in phrases)),
                }
            },
        },
    )["hits"]["total"]["value"]
    passages: dict[tuple[str, str], LegalSearchPassage] = {}
    for group, phrases, size in query_groups:
        response = client.search(
            index_name,
            {
                "size": size,
                "query": {"bool": {"filter": filters, "minimum_should_match": 1, "should": _query_phrases(phrases)}},
                "_source": fields,
                "highlight": {
                    "pre_tags": ["<pvr-role-hit>"],
                    "post_tags": ["</pvr-role-hit>"],
                    "fields": {"body_text": {"fragment_size": 5000, "number_of_fragments": 3}},
                },
            },
        )
        for hit in response["hits"]["hits"]:
            source = hit["_source"]
            document_id = str(uuid.UUID(source["document_id"]))
            label = source.get("email_subject") or source.get("original_filename") or "Matter document"
            metadata = " ".join(str(value) for field in ("email_from", "email_sent_at") if (value := source.get(field)))
            firm_addresses = _firm_addresses(source, firms) if firms else None
            if firm_addresses == []:
                continue
            fragments = hit.get("highlight", {}).get("body_text") or [""]
            for fragment in fragments:
                passage_text = re.sub(r"</?pvr-role-hit>", "", fragment).strip()
                value = "\n".join(part for part in (label, metadata, passage_text) if part)
                passage: LegalSearchPassage = {
                    "passage_id": str(len(passages) + 1),
                    "document_id": document_id,
                    "document_label": label,
                    "query_group": group,
                    "text": value[:6500],
                }
                if firm_addresses is not None:
                    passage["firm_addresses"] = firm_addresses
                passages.setdefault((document_id, value), passage)
    return list(passages.values()), count


def _firm_addresses(source: dict, firms: dict) -> list[str]:
    addresses = set()
    for field in PARTICIPANT_FIELDS:
        values = source.get(field)
        for value in values if isinstance(values, list) else [values]:
            if isinstance(value, str):
                addresses.update(email for email in extract_metadata_emails(value) if email.rsplit("@", 1)[1] in firms)
    return sorted(addresses)


def _flat(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _person_key(name: str) -> tuple[str, ...]:
    name = re.sub(r"\([^)]*\)", "", _flat(name)).strip()
    name = re.sub(r"(?:,\s*|\s+)(?:jr|sr|ii|iii|iv)\.?$", "", name)
    if "," in name:
        last, first = name.split(",", 1)
        name = f"{first} {last}"
    return tuple(part for part in re.findall(r"[^\W_]+", name) if len(part) > 1)


def _roster_roles(passages: list[dict[str, str]]) -> list[dict[str, str]]:
    """Read explicit name/title pairs from roster-style search excerpts."""
    roles = []
    for passage in passages:
        # Preserve source formatting for the citation while matching clean line values.
        lines = (line for line in re.finditer(r"[^\r\n]+", passage["text"]) if line.group().strip())
        pairs = []
        for name_line, title_line in pairwise(lines):
            title = title_line.group().strip()
            if not _ROSTER_TITLE.fullmatch(title):
                continue
            name = re.sub(r"\s*(?:\*+|\(\d+\))$", "", name_line.group().strip()).strip()
            if not _ROSTER_NAME.fullmatch(name) or _ROSTER_TITLE.fullmatch(name):
                continue
            pairs.append(
                {
                    "name": name,
                    "title": title,
                    "organization": "",
                    "source_kind": "roster",
                    "quote": passage["text"][name_line.start() : title_line.end()].strip(),
                    "document_id": passage["document_id"],
                    "document_label": passage["document_label"],
                }
            )
        # Require multiple pairs and an expanded legal title before interpreting abbreviations in a roster.
        if len(pairs) >= 3 and any(
            re.search(r"\b(?:counsel|attorney|legal|paralegal)\b", pair["title"], re.IGNORECASE) for pair in pairs
        ):
            roles.extend(pairs)
    return roles


def _verified_roles(output: dict, passages: list[dict[str, str]]) -> list[dict]:
    by_id = {passage["passage_id"]: passage for passage in passages}
    verified = []
    for raw in output["roles"]:
        passage = by_id.get(raw["passage_id"])
        quote = _flat(raw["quote"])
        if (
            not passage
            or len(_person_key(raw["name"])) < 2
            or not _flat(raw["title"])
            or quote not in _flat(passage["text"])
            or _flat(raw["name"]) not in quote
            or _flat(raw["title"]) not in quote
        ):
            continue
        organization = raw["organization"].strip()
        if organization and _flat(organization) not in _flat(passage["text"]):
            organization = ""
        verified.append(
            {
                "name": raw["name"].strip(),
                "title": raw["title"].strip(),
                "organization": organization,
                "quote": raw["quote"].strip(),
                "document_id": passage["document_id"],
                "document_label": passage["document_label"],
            }
        )
    return verified


def _match_roles(
    roles: list[dict],
    inventory: dict,
    domains: dict[str, dict],
    *,
    source_firm_addresses: dict[str, set[str]] | None = None,
) -> list[dict]:
    people: dict[tuple[str, ...], set[str]] = defaultdict(set)
    display_matches: set[tuple[tuple[str, ...], str]] = set()
    for identity in inventory.get("identities", []):
        address = identity["email_address"].casefold()
        names = [_person_key(row["value"]) for row in identity["display_names"]]
        display_matches.update((name, address) for name in names)
        names.append(_person_key(address.split("@", 1)[0]))
        for name in names:
            if len(name) >= 2:
                people[name].add(address)

    resolved = {}
    citation_keys = defaultdict(set)
    known_organizations = {_flat(organization["name"]) for organization in domains.values()}
    for role in roles:
        name = _person_key(role["name"])
        addresses = people.get(name, set())
        if source_firm_addresses is not None:
            if _LEGAL_SUPPORT_TITLE.search(role["title"]):
                continue
            addresses = addresses.intersection(source_firm_addresses.get(role["document_id"], set()))
        # A named employer may resolve a collision across domains whose organization was confirmed.
        employer_matches = {
            address
            for address in addresses
            if (organization := domains.get(address.rsplit("@", 1)[1]))
            and role["organization"]
            and _flat(organization["name"]) == _flat(role["organization"])
        }
        if _flat(role["organization"]) in known_organizations or employer_matches:
            addresses = employer_matches
        groups = set()
        for address in addresses:
            domain = address.rsplit("@", 1)[1]
            groups.add(domains[domain]["id"] if domain in domains else domain)
        if len(groups) != 1:
            addresses = set()
        organization_id = (
            str(next(iter(groups))) if addresses and (employer_matches or source_firm_addresses is not None) else None
        )
        if source_firm_addresses is not None and organization_id is None:
            continue
        organization = role["organization"]
        if source_firm_addresses is not None:
            organization = domains[min(addresses).rsplit("@", 1)[1]]["name"]
        candidate_key = (tuple(sorted(addresses)), name, _flat(role["title"]), _flat(organization))
        if candidate_key not in resolved:
            resolved[candidate_key] = {
                **role,
                "organization": organization,
                "emails": sorted(addresses),
                "organization_id": organization_id,
                "ambiguous_domains": len(groups) > 1,
                "display_match": any((name, address) in display_matches for address in addresses),
                "citations": [],
            }
        if "document_id" in role:
            key = (role["document_id"], _flat(role["quote"]))
            if key not in citation_keys[candidate_key]:
                citation_keys[candidate_key].add(key)
                resolved[candidate_key]["citations"].append(_citation(role))
    # A signature may omit the employer printed in a roster. Combine those
    # citations only when the same name, email set and title point to one employer.
    employers = defaultdict(list)
    for key in resolved:
        if key[-1]:
            employers[key[:-1]].append(key)
    for identity, named in employers.items():
        anonymous_key = (*identity, "")
        if len(named) == 1 and anonymous_key in resolved:
            target = named[0]
            for source in resolved.pop(anonymous_key)["citations"]:
                if (source["document_id"], _flat(source["quote"])) not in citation_keys[target]:
                    resolved[target]["citations"].append(source)
    return list(resolved.values())


def _citation(role: dict) -> dict:
    return {
        "document_id": role["document_id"],
        "document_label": role["document_label"],
        "quote": role["quote"],
        "source_kind": role.get("source_kind", "passage"),
    }


def _explain_candidates(candidates: list[dict], mode: DiscoveryMode) -> None:
    """Freeze explanations with the run. Older artifacts retain only the first citation."""
    by_name = defaultdict(list)
    for candidate in candidates:
        by_name[_person_key(candidate["name"])].append(candidate)
    for candidate in candidates:
        if "confidence" in candidate:
            continue
        legacy = "citations" not in candidate
        sources = candidate.setdefault("citations", [_citation(candidate)])
        count = len({source["document_id"] for source in sources})
        emails = candidate["emails"]
        warnings = []
        other_roles = []
        for other in by_name[_person_key(candidate["name"])]:
            if other is candidate:
                continue
            if _flat(other["title"]) != _flat(candidate["title"]):
                warnings.append("The same name appears with a different title.")
            if (
                other["organization"] and candidate["organization"]
                and _flat(other["organization"]) != _flat(candidate["organization"])
            ):
                warnings.append("The same name appears with another organization.")
            if set(other["emails"]) != set(emails):
                warnings.append("The same name has different email matches. Verify the identity.")
            other_roles.append({**_citation(other), "title": other["title"], "organization": other["organization"]})

        reasons = [
            f"{count} distinct documents pair this name with the cited title."
            if count > 1 else "One document pairs this name with the cited title."
        ]
        if not emails:
            warnings.append(
                "The name matches participants across multiple organizations or domains."
                if candidate.get("ambiguous_domains") else "No unambiguous participant email was found."
            )
        elif legacy:
            reasons.append("The original run matched this name to the participant inventory.")
        elif candidate["display_match"]:
            reasons.append("The name matches a participant display name.")
        else:
            reasons.append("The name matches the part of a participant email address before @.")
        if len(emails) > 1:
            warnings.append("Several email addresses matched. Check that they belong to the same person.")
        if mode == "outside_counsel":
            domain = emails[0].rsplit("@", 1)[-1]
            reasons.append(f"The cited correspondence includes a participant at {domain}, "
                           f"a confirmed email domain for {candidate['organization']}.")
        elif candidate.get("organization_id"):
            reasons.append("The employer named in the passage matches the organization confirmed for the email domain.")
        elif candidate["organization"]:
            reasons.append("The passage names the organization, but its email domain was not verified for this match.")
        if legacy:
            reasons.append("This earlier run retained only one citation per role.")
        candidate.update(
            mode=mode,
            document_count=count,
            reasons=reasons,
            warnings=list(dict.fromkeys(warnings)),
            other_roles=other_roles,
            confidence="low" if warnings else "high" if count >= 2 else "medium",
        )


def _publish_proposals(db: Session, run: WorkflowRun, matter: Matter, candidates: list[dict]) -> int:
    existing = list(db.scalars(select(MatterEntity).where(MatterEntity.matter_id == matter.id)))
    used_addresses = {entity.normalized_email for entity in existing if entity.normalized_email}
    existing_names = {_person_key(entity.display_name) for entity in existing if entity.display_name}
    # A person can appear with conflicting titles in dated sources. Keep those findings
    # in the result for review, and propose only a single directory entry for the person.
    published = 0
    for index, candidate in enumerate(candidates):
        emails = candidate["emails"]
        candidate["publication_status"] = "NO_UNAMBIGUOUS_EMAIL"
        if not emails:
            continue
        name = _person_key(candidate["name"])
        if name in existing_names or used_addresses.intersection(emails):
            candidate["publication_status"] = "EXISTING_ENTITY"
            continue
        organization_id = candidate["organization_id"]
        try:
            with db.begin_nested():
                entity = create_entity(
                    db,
                    matter=matter,
                    entity_type="PERSON",
                    display_name=candidate["name"],
                    email=emails[0],
                    title=candidate["title"],
                    organization_id=uuid.UUID(organization_id) if organization_id else None,
                    status="PROPOSED",
                    actor_type="AGENT",
                    workflow_run_id=run.id,
                    description="Proposed by Legal team discovery.",
                    event_context={"matter_document_id": candidate["document_id"], "legal_team_candidate_index": index},
                )
                for email in emails[1:]:
                    add_variant(
                        db, canonical=entity, display_name=None, email=email, actor_type="AGENT", workflow_run_id=run.id
                    )
        except MatterEntityConflict:
            candidate["publication_status"] = "EXISTING_ENTITY"
            continue
        except IntegrityError as exc:
            if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) != "uq_matter_entity_matter_email":
                raise
            candidate["publication_status"] = "EXISTING_ENTITY"
            continue
        used_addresses.update(emails)
        existing_names.add(name)
        candidate["publication_status"] = "PROPOSED"
        candidate["entity_id"] = str(entity.id)
        published += 1
    return published


def load_legal_team_result(run: WorkflowRun, artifact_id: uuid.UUID, actor_id: uuid.UUID) -> dict:
    content = io.BytesIO()
    copy_workflow_artifact_content(
        artifact_id=artifact_id,
        destination=content,
        actor_user_id=actor_id,
        tenant_id=run.tenant_id,
        client_id=run.client_id,
    )
    result = json.loads(content.getvalue())
    if result.get("kind") != RESULT_KIND or result.get("run_id") != str(run.id):
        raise LegalTeamDiscoveryError("Legal team discovery result does not match this run.")
    _explain_candidates(result["candidates"], result.get("mode", run.input_snapshot.get("mode", "legal_team")))
    return result


def run_legal_team_discovery(run_id: uuid.UUID, *, session_factory: sessionmaker[Session]) -> None:
    with session_factory() as db:
        run = db.get(WorkflowRun, run_id)
        if run is None or run.workflow_key != LEGAL_TEAM_DISCOVERY_SPEC.key:
            raise LegalTeamDiscoveryError("Legal team discovery run not found.")
        if run.status in {"COMPLETED", "COMPLETED_WITH_ERRORS"}:
            return
        matter = db.get(Matter, run.matter_id)
        actor = db.get(User, run.initiated_by_user_id)
        analysis = db.get(MatterIdentityAnalysis, uuid.UUID(run.input_snapshot["identity_analysis_id"]))
        scope = ResourceRef.matter(run.matter_id)
        if (
            not matter
            or not actor
            or not all(user_can(db, actor, key, scope) for key in ("entity.manage", "document.view"))
        ):
            raise PermissionError("Legal team discovery requires entity management and document access.")
        if (
            not analysis
            or analysis.matter_id != matter.id
            or str(analysis.result_artifact_id) != run.input_snapshot["identity_artifact_id"]
        ):
            raise LegalTeamDiscoveryError("The pinned participant inventory is unavailable.")
        step = db.scalar(select(WorkflowStepRun).where(WorkflowStepRun.workflow_run_id == run.id))
        skill = db.get(SkillDefinitionVersion, uuid.UUID(run.configuration_snapshot["skill_version_id"]))
        if step is None or skill is None:
            raise LegalTeamDiscoveryError("The pinned legal role extraction skill is unavailable.")
        domains = {
            domain.normalized_domain: {
                "id": str(entity.id),
                "name": entity.display_name or "",
                "category": entity.organization_category,
            }
            for domain, entity in db.execute(
                select(MatterEntityDomain, MatterEntity)
                .join(MatterEntity, MatterEntity.id == MatterEntityDomain.entity_id)
                .where(MatterEntity.matter_id == matter.id, MatterEntity.status == "CONFIRMED")
            )
        }
        run.status = step.status = "RUNNING"
        run.current_stage = "SEARCHING_DOCUMENTS"
        run.started_at = run.started_at or utcnow()
        step.started_at = step.started_at or run.started_at
        db.commit()

        access = {"actor_user_id": actor.id, "tenant_id": run.tenant_id, "client_id": matter.client_id}
        derivation = canonical_hash({"kind": RESULT_KIND, "run_id": str(run.id)})
        artifact = find_workflow_artifact_reference(
            artifact_type=ArtifactType.IDENTITY_ANALYSIS_RESULT,
            derivation_key=derivation,
            **access,
        )
        if artifact is None:
            inventory = _read_inventory(analysis, matter, actor_user_id=actor.id)
            passages, count = _search_passages(run)
            firms = run.input_snapshot.get("firm_domains")
            document_ids = {uuid.UUID(passage["document_id"]) for passage in passages}
            live_ids = {
                str(value)
                for value in db.scalars(
                    select(MatterDocument.id).where(
                        MatterDocument.matter_id == matter.id,
                        MatterDocument.id.in_(document_ids),
                    )
                )
            }
            passages = [passage for passage in passages if passage["document_id"] in live_ids]
            source_firm_addresses = None
            if firms is not None:
                source_firm_addresses = defaultdict(set)
                for passage in passages:
                    for email in passage.get("firm_addresses", []):
                        domain = email.rsplit("@", 1)[1]
                        current = domains.get(domain, {})
                        if current.get("category") == "LAW_FIRM" and current.get("id") == firms.get(domain, {}).get(
                            "id"
                        ):
                            source_firm_addresses[passage["document_id"]].add(email)
            run.current_stage = "EXTRACTING_ROLES"
            run.progress_total = len(passages)
            run.progress_unit = "passages"
            run.progress_completed = 0
            step.total_count = (len(passages) + PASSAGE_BATCH_SIZE - 1) // PASSAGE_BATCH_SIZE
            step.completed_count = 0
            step.failed_count = 0
            db.commit()
            roles = _roster_roles(passages)
            failed_packets = 0
            rejected_role_count = 0
            for offset in range(0, len(passages), PASSAGE_BATCH_SIZE):
                packet = passages[offset : offset + PASSAGE_BATCH_SIZE]
                try:
                    output, _ = asyncio.run(
                        execute_skill_run(
                            db,
                            workflow=run,
                            step=step,
                            skill_version=skill,
                            scope_type="MATTER_IDENTITY_ANALYSIS",
                            scope_id=analysis.id,
                            stable_context={"task": "Find named legal team members."},
                            dynamic_input={"passages": packet},
                            cache_identity={"packet": canonical_hash(packet)},
                            additional_instructions=(
                                "Find named lawyers at the participating law firms. Use applicable titles such as "
                                "partner, attorney, and of counsel when stated in the passage. Treat firm addresses as "
                                "participant metadata. Identify the lawyer and cite their title. Skip legal support "
                                "staff and do not infer an attorney-client or representation relationship."
                            )
                            if firms
                            else None,
                            usage_job_type=RESULT_KIND,
                            model=run.configuration_snapshot["model"],
                        )
                    )
                except ModelExecutionError:
                    failed_packets += 1
                    step.failed_count += 1
                else:
                    verified = _verified_roles(output, packet)
                    roles.extend(verified)
                    rejected_role_count += len(output["roles"]) - len(verified)
                step.completed_count += 1
                run.progress_completed = offset + len(packet)
                run.last_heartbeat_at = utcnow()
                db.commit()
            result = {
                "kind": RESULT_KIND,
                "run_id": str(run.id),
                "matched_document_count": count,
                "selected_document_count": len({passage["document_id"] for passage in passages}),
                "failed_packet_count": failed_packets,
                "rejected_role_count": rejected_role_count,
                "mode": run.input_snapshot.get("mode", "legal_team"),
                "candidates": _match_roles(roles, inventory, domains, source_firm_addresses=source_firm_addresses),
                "queries": [
                    list(phrases) for _, phrases, _ in (OUTSIDE_COUNSEL_QUERY_GROUPS if firms else QUERY_GROUPS)
                ],
            }
            _explain_candidates(result["candidates"], result["mode"])
            run.current_stage = "PUBLISHING_RESULTS"
            db.commit()
            content = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
            artifact, _ = store_workflow_artifact(
                content=io.BytesIO(content),
                artifact_type=ArtifactType.IDENTITY_ANALYSIS_RESULT,
                schema_version=1,
                core_scope_kind="MATTER",
                core_scope_id=matter.id,
                derivation_key=derivation,
                content_hash=canonical_hash(result),
                byte_length=len(content),
                media_type="application/json",
                filename=f"legal-team-discovery-{run.id}.json",
                producer_kind="CORE",
                producer_run_id=run.id,
                artifact_metadata={"kind": RESULT_KIND},
                lineage=[
                    WorkflowArtifactLineageInput(
                        source_kind="WORKFLOW_ARTIFACT",
                        source_artifact_id=analysis.result_artifact_id,
                    )
                ],
                **access,
            )
        else:
            run.current_stage = "PUBLISHING_RESULTS"
            db.commit()
            result = load_legal_team_result(run, artifact.artifact_id, actor.id)

        # Serialize proposal publication across discovery runs for the same matter.
        db.execute(select(Matter.id).where(Matter.id == matter.id).with_for_update(key_share=True))
        published = _publish_proposals(db, run, matter, result["candidates"])
        run.progress = {
            "result_artifact_id": str(artifact.artifact_id),
            "proposed_count": published,
            "candidate_count": len(result["candidates"]),
            "failed_packet_count": result["failed_packet_count"],
            "matched_document_count": result["matched_document_count"],
            "selected_document_count": result["selected_document_count"],
            "rejected_role_count": result["rejected_role_count"],
        }
        run.status = "COMPLETED_WITH_ERRORS" if result["failed_packet_count"] else "COMPLETED"
        run.current_stage = run.status
        step.status = run.status
        step.completed_at = run.completed_at = utcnow()
        record_audit(
            db,
            tenant_id=run.tenant_id,
            actor_user_id=actor.id,
            action="legal_team_discovery.completed",
            target_type="workflow_run",
            target_id=run.id,
            details=run.progress,
        )
        db.commit()


def fail_legal_team_discovery(db: Session, run_id: uuid.UUID, message: str | None) -> None:
    run = db.get(WorkflowRun, run_id)
    if not run or run.status not in {"QUEUED", "RUNNING"}:
        return
    if message is None:
        message = {
            "SEARCHING_DOCUMENTS": "Legal team discovery could not load the participant inventory or search the matter.",
            "EXTRACTING_ROLES": "Legal team discovery could not finish analyzing the matching excerpts.",
            "PUBLISHING_RESULTS": "Excerpt analysis finished, but legal team discovery could not save or publish its results.",
        }.get(run.current_stage, "Legal team discovery could not start.")
    run.status = run.current_stage = "FAILED"
    run.failure_summary = message
    run.completed_at = utcnow()
    step = db.scalar(select(WorkflowStepRun).where(WorkflowStepRun.workflow_run_id == run_id))
    if step is not None:
        step.status = "FAILED"
        step.error_message = message
        step.completed_at = run.completed_at
