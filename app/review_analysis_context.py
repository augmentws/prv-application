from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select

from app.authorization import ResourceRef, can
from app.dependencies import Principal
from app.family_coding_consistency import (
    FAMILY_CONSISTENCY_PREVIEW_LIMIT,
    batch_coding_fields,
    own_reviewer_coding,
    supports_family_coding_preview,
)
from app.models import Client, Matter, ReviewBatch, ReviewBatchCodingField
from app.review_batch_access import (
    can_manage_batch_assignment,
    get_scoped_review_batch,
    require_batch_assignment,
    require_review_batch_matter,
)


class ContextPageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=25, ge=1, le=100)
    after_id: UUID | None = Field(default=None, description="Pass the next_after_id from the preceding page.")


class MatterListRequest(ContextPageRequest):
    name_contains: str | None = Field(default=None, min_length=1, max_length=200)


class BatchListRequest(MatterListRequest):
    matter_id: UUID


class BatchCodingContextRequest(ContextPageRequest):
    matter_id: UUID
    batch_id: UUID


class MatterOption(BaseModel):
    matter_id: UUID
    name: str
    client_id: UUID
    client_name: str


class MatterPage(BaseModel):
    matters: list[MatterOption]
    next_after_id: UUID | None


class BatchOption(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    status: str
    document_count: int


class BatchPage(BaseModel):
    matter_id: UUID
    batches: list[BatchOption]
    next_after_id: UUID | None


class CodingFieldOption(BaseModel):
    metadata_definition_id: UUID
    display_name: str
    type: Literal["BOOLEAN", "ENUM"]


class BatchCodingContext(BaseModel):
    matter_id: UUID
    batch: BatchOption
    reviewer_revision: int | None
    family_preview_document_limit: int
    fields: list[CodingFieldOption]
    next_after_id: UUID | None


def list_review_matters(principal: Principal, payload: MatterListRequest) -> MatterPage:
    db = principal.db
    statement = (
        select(Matter.id, Matter.name, Client.id.label("client_id"), Client.name.label("client_name"))
        .join(Client, Client.id == Matter.client_id)
        .where(Matter.status == "ACTIVE")
        .order_by(Matter.id)
    )
    if not principal.is_root_admin:
        statement = statement.where(Client.tenant_id == principal.user.tenant_id)
    if payload.after_id is not None:
        statement = statement.where(Matter.id > payload.after_id)
    if payload.name_contains is not None:
        statement = statement.where(Matter.name.icontains(payload.name_contains, autoescape=True))

    matters = []
    with db.execute(statement.execution_options(yield_per=100)) as rows:
        for row in rows:
            if can(db, principal, "matter.view", ResourceRef.matter(row.id)):
                matters.append(
                    MatterOption(matter_id=row.id, name=row.name, client_id=row.client_id, client_name=row.client_name)
                )
                if len(matters) > payload.limit:
                    break
    page = matters[: payload.limit]
    return MatterPage(matters=page, next_after_id=page[-1].matter_id if len(matters) > payload.limit else None)


def list_visible_review_batches(principal: Principal, payload: BatchListRequest) -> BatchPage:
    db = principal.db
    require_review_batch_matter(db, payload.matter_id, principal, "batch.view")
    statement = (
        select(ReviewBatch)
        .where(ReviewBatch.matter_id == payload.matter_id, ReviewBatch.status != "ARCHIVED")
        .order_by(ReviewBatch.id)
        .limit(payload.limit + 1)
    )
    if not can_manage_batch_assignment(db, principal, payload.matter_id):
        statement = statement.where(
            or_(ReviewBatch.assigned_user_id.is_(None), ReviewBatch.assigned_user_id == principal.user.id)
        )
    if payload.after_id is not None:
        statement = statement.where(ReviewBatch.id > payload.after_id)
    if payload.name_contains is not None:
        statement = statement.where(ReviewBatch.name.icontains(payload.name_contains, autoescape=True))

    batches = db.scalars(statement).all()
    page = [BatchOption.model_validate(batch) for batch in batches[: payload.limit]]
    return BatchPage(
        matter_id=payload.matter_id,
        batches=page,
        next_after_id=page[-1].id if len(batches) > payload.limit else None,
    )


def get_batch_coding_context(principal: Principal, payload: BatchCodingContextRequest) -> BatchCodingContext:
    db = principal.db
    require_review_batch_matter(db, payload.matter_id, principal, "batch.review")
    batch = get_scoped_review_batch(db, payload.matter_id, payload.batch_id)
    require_batch_assignment(db, principal, batch)
    if batch.status == "ARCHIVED":
        raise HTTPException(status_code=404, detail="Review batch not found")

    statement = batch_coding_fields(batch.id).order_by(
        ReviewBatchCodingField.metadata_definition_id, ReviewBatchCodingField.id
    )
    if payload.after_id is not None:
        statement = statement.where(ReviewBatchCodingField.metadata_definition_id > payload.after_id)
    fields = []
    last_definition_id = None
    with db.scalars(statement.execution_options(yield_per=100)) as rows:
        for field in rows:
            if field.metadata_definition_id == last_definition_id:
                continue
            last_definition_id = field.metadata_definition_id
            if supports_family_coding_preview(field):
                fields.append(
                    CodingFieldOption(
                        metadata_definition_id=field.metadata_definition_id,
                        display_name=field.definition_snapshot["display_name"],
                        type=field.definition_snapshot["type"],
                    )
                )
                if len(fields) > payload.limit:
                    break
    coding = own_reviewer_coding(principal, batch.id)
    page = fields[: payload.limit]
    return BatchCodingContext(
        matter_id=payload.matter_id,
        batch=BatchOption.model_validate(batch),
        reviewer_revision=coding.revision if coding else None,
        family_preview_document_limit=FAMILY_CONSISTENCY_PREVIEW_LIMIT,
        fields=page,
        next_after_id=page[-1].metadata_definition_id if len(fields) > payload.limit else None,
    )
