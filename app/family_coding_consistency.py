from collections import defaultdict
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.artifact_gateway import get_collection_item_grouping_snapshots
from app.dependencies import Principal
from app.document_metadata import event_value
from app.models import (
    Matter,
    MatterDocument,
    ReviewBatch,
    ReviewBatchCodingField,
    ReviewBatchCodingGroup,
    ReviewBatchDocument,
    ReviewBatchReviewerCoding,
)
from app.review_batch_access import get_scoped_review_batch, require_batch_assignment, require_review_batch_matter
from app.reviewer_coding import resolve_reviewer_coding_as_of

FAMILY_CONSISTENCY_PREVIEW_LIMIT = 500


class FamilyCodingPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matter_id: UUID
    batch_id: UUID
    metadata_definition_id: UUID
    reviewer_revision: int | None = Field(default=None, ge=0)


class FamilyCodingDocument(BaseModel):
    document_id: UUID
    value: bool | str


class FamilyCodingConflict(BaseModel):
    collection_id: UUID
    family_id: UUID
    coded_documents: list[FamilyCodingDocument]
    uncoded_document_count: int


class FamilyCodingConsistencyPreview(BaseModel):
    schema_version: Literal[1] = 1
    batch_id: UUID
    metadata_definition_id: UUID
    reviewer_coding_id: UUID
    reviewer_revision: int
    document_count: int
    missing_family_data_count: int
    no_family_count: int
    comparable_family_count: int
    conflicts: list[FamilyCodingConflict]


class FamilyCodingPreviewTooLarge(ValueError):
    pass


def batch_coding_fields(batch_id: UUID):
    return (
        select(ReviewBatchCodingField)
        .join(ReviewBatchCodingGroup)
        .where(ReviewBatchCodingGroup.review_batch_id == batch_id)
    )


def supports_family_coding_preview(field: ReviewBatchCodingField) -> bool:
    return (
        field.definition_snapshot.get("type") in {"BOOLEAN", "ENUM"}
        and field.definition_snapshot.get("cardinality") == "SINGLE"
    )


def own_reviewer_coding(principal: Principal, batch_id: UUID) -> ReviewBatchReviewerCoding | None:
    return principal.db.scalar(
        select(ReviewBatchReviewerCoding).where(
            ReviewBatchReviewerCoding.review_batch_id == batch_id,
            ReviewBatchReviewerCoding.reviewer_user_id == principal.user.id,
        )
    )


def build_family_coding_preview(
    db: Session,
    *,
    matter: Matter,
    batch: ReviewBatch,
    coding: ReviewBatchReviewerCoding,
    metadata_definition_id: UUID,
    revision: int,
    actor_user_id: UUID,
) -> FamilyCodingConsistencyPreview:
    documents = db.execute(
        select(MatterDocument.id, MatterDocument.source_collection_id, MatterDocument.collection_item_id)
        .join(ReviewBatchDocument, ReviewBatchDocument.matter_document_id == MatterDocument.id)
        .where(ReviewBatchDocument.review_batch_id == batch.id, MatterDocument.matter_id == matter.id)
        .order_by(ReviewBatchDocument.sequence_number)
        .limit(FAMILY_CONSISTENCY_PREVIEW_LIMIT + 1)
    ).all()
    if len(documents) > FAMILY_CONSISTENCY_PREVIEW_LIMIT:
        raise FamilyCodingPreviewTooLarge(
            f"Family coding preview supports at most {FAMILY_CONSISTENCY_PREVIEW_LIMIT} documents"
        )

    snapshots = get_collection_item_grouping_snapshots(
        item_ids=[document.collection_item_id for document in documents],
        actor_user_id=actor_user_id,
        tenant_id=matter.client.tenant_id,
        client_id=matter.client_id,
    )
    families: dict[tuple[UUID, UUID], list[UUID]] = defaultdict(list)
    missing_family_data_count = no_family_count = 0
    for document in documents:
        snapshot = snapshots.get(document.collection_item_id)
        if snapshot is None:
            missing_family_data_count += 1
        elif snapshot.family_id is None:
            no_family_count += 1
        else:
            families[document.source_collection_id, snapshot.family_id].append(document.id)

    coding_at_revision = resolve_reviewer_coding_as_of(
        db,
        reviewer_coding_id=coding.id,
        revision=revision,
        document_ids=[document_id for members in families.values() if len(members) > 1 for document_id in members],
        metadata_definition_ids=[metadata_definition_id],
    )
    completed_ids = {row.matter_document_id for row in coding_at_revision.documents if row.status == "COMPLETED"}
    coded_values = {
        row.matter_document_id: value
        for row in coding_at_revision.values
        if row.matter_document_id in completed_ids and isinstance(value := event_value(row), (bool, str))
    }

    comparable_family_count = 0
    conflicts = []
    for (collection_id, family_id), members in families.items():
        coded_documents = [
            FamilyCodingDocument(document_id=document_id, value=coded_values[document_id])
            for document_id in members
            if document_id in coded_values
        ]
        if len(coded_documents) < 2:
            continue
        comparable_family_count += 1
        if len({document.value for document in coded_documents}) > 1:
            conflicts.append(
                FamilyCodingConflict(
                    collection_id=collection_id,
                    family_id=family_id,
                    coded_documents=coded_documents,
                    uncoded_document_count=len(members) - len(coded_documents),
                )
            )

    return FamilyCodingConsistencyPreview(
        batch_id=batch.id,
        metadata_definition_id=metadata_definition_id,
        reviewer_coding_id=coding.id,
        reviewer_revision=revision,
        document_count=len(documents),
        missing_family_data_count=missing_family_data_count,
        no_family_count=no_family_count,
        comparable_family_count=comparable_family_count,
        conflicts=conflicts,
    )


def preview_family_coding(
    principal: Principal,
    payload: FamilyCodingPreviewRequest,
) -> FamilyCodingConsistencyPreview:
    db = principal.db
    matter = require_review_batch_matter(db, payload.matter_id, principal, "batch.review")
    batch = get_scoped_review_batch(db, payload.matter_id, payload.batch_id)
    require_batch_assignment(db, principal, batch)
    if batch.status != "READY":
        raise HTTPException(status_code=409, detail="Review batch is not ready")

    field = db.scalar(
        batch_coding_fields(batch.id)
        .where(ReviewBatchCodingField.metadata_definition_id == payload.metadata_definition_id)
        .order_by(ReviewBatchCodingField.id)
        .limit(1)
    )
    if field is None:
        raise HTTPException(status_code=404, detail="Coding field not found in this review batch")
    if not supports_family_coding_preview(field):
        raise HTTPException(status_code=422, detail="Select a single-value Boolean or enum coding field")

    coding = own_reviewer_coding(principal, batch.id)
    if coding is None:
        raise HTTPException(status_code=404, detail="Reviewer coding has not been started")
    revision = coding.revision if payload.reviewer_revision is None else payload.reviewer_revision
    if revision > coding.revision:
        raise HTTPException(status_code=422, detail="Reviewer coding revision does not exist")
    try:
        return build_family_coding_preview(
            db,
            matter=matter,
            batch=batch,
            coding=coding,
            metadata_definition_id=payload.metadata_definition_id,
            revision=revision,
            actor_user_id=principal.user.id,
        )
    except FamilyCodingPreviewTooLarge as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
