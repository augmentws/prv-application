from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

import jwt
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.authorization import ResourceRef, require
from app.config import Settings, get_settings
from app.dependencies import Principal
from app.models import MatterDocument, ReviewBatch, ReviewBatchDocument, utcnow
from app.review_batch_access import get_scoped_review_batch, require_batch_assignment, require_review_batch_matter
from app.routers.review_batches import create_review_batch_from_selection
from app.routers.search import execute_matter_search
from app.schemas import MatterSearchRequest, ReviewBatchCreate, ReviewBatchStatus
from app.search.agent_documents import SEARCH_SOURCE_PATHS, DocumentSearchLabels, document_search_labels

PREVIEW_LIFETIME = timedelta(minutes=15)


class ReviewBatchSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matter_id: UUID
    name: str = Field(min_length=1, max_length=200)
    document_ids: list[UUID] = Field(
        min_length=1, max_length=200, description="Selected document IDs from search_documents, in batch order."
    )
    source_batch_id: UUID | None = Field(default=None, description="Supply the batch ID for batch-scoped results.")

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: object) -> object:
        return " ".join(value.split()) if isinstance(value, str) else value

    @field_validator("document_ids")
    @classmethod
    def validate_document_ids(cls, value: list[UUID]) -> list[UUID]:
        if len(value) != len(set(value)):
            raise ValueError("Document IDs must be unique")
        return value


class ReviewBatchSelectionPreview(BaseModel):
    matter_id: UUID
    name: str
    source_batch_id: UUID | None
    document_count: int
    documents: list[DocumentSearchLabels]
    preview_token: str
    expires_at: datetime


class ReviewBatchConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_token: str = Field(min_length=1, max_length=15_000)
    confirmed: Literal[True] = Field(description="Set to true after the operator approves the displayed preview.")

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmation(cls, value: object) -> Literal[True]:
        if value is not True:
            raise ValueError("Operator confirmation is required")
        return True


class ReviewBatchCreationReceipt(BaseModel):
    batch_id: UUID
    status: ReviewBatchStatus


class _PreviewClaims(BaseModel):
    sub: UUID
    jti: UUID
    exp: datetime
    selection: ReviewBatchSelectionRequest


def _preview_audience(settings: Settings) -> str:
    return f"{settings.jwt_audience}:mcp-review-batch-preview"


def _validate_selection(principal: Principal, selection: ReviewBatchSelectionRequest) -> None:
    db = principal.db
    statement = select(MatterDocument.id).where(
        MatterDocument.matter_id == selection.matter_id, MatterDocument.id.in_(selection.document_ids)
    )
    if selection.source_batch_id is not None:
        require(db, principal, "batch.review", ResourceRef.matter(selection.matter_id))
        batch = get_scoped_review_batch(db, selection.matter_id, selection.source_batch_id)
        require_batch_assignment(db, principal, batch)
        if batch.status != "READY":
            raise HTTPException(status_code=409, detail="Source review batch is not ready")
        statement = statement.join(
            ReviewBatchDocument, ReviewBatchDocument.matter_document_id == MatterDocument.id
        ).where(ReviewBatchDocument.review_batch_id == batch.id)
    if len(set(db.scalars(statement))) != len(selection.document_ids):
        raise HTTPException(status_code=404, detail="One or more selected documents are unavailable in this scope")


def preview_review_batch_creation(
    principal: Principal, selection: ReviewBatchSelectionRequest
) -> ReviewBatchSelectionPreview:
    db = principal.db
    matter = require_review_batch_matter(db, selection.matter_id, principal, "batch.create")
    require(db, principal, "document.view", ResourceRef.matter(matter.id))
    _validate_selection(principal, selection)

    settings = get_settings()
    result = execute_matter_search(
        matter,
        MatterSearchRequest(size=len(selection.document_ids)),
        db=db,
        settings=settings,
        required_filters=[{"ids": {"values": [str(document_id) for document_id in selection.document_ids]}}],
        source_paths=SEARCH_SOURCE_PATHS,
    )
    if result.timed_out:
        raise HTTPException(status_code=503, detail="The document preview timed out. Try previewing again.")
    hits = {hit.document_id: hit for hit in result.hits}
    if not set(selection.document_ids).issubset(hits):
        raise HTTPException(status_code=409, detail="One or more selected documents are missing from search")

    expires_at = (utcnow() + PREVIEW_LIFETIME).replace(microsecond=0)
    token = jwt.encode(
        {
            "iss": settings.jwt_issuer,
            "aud": _preview_audience(settings),
            "sub": str(principal.user.id),
            "jti": str(uuid4()),
            "exp": int(expires_at.timestamp()),
            "selection": selection.model_dump(mode="json"),
        },
        settings.jwt_secret,
        algorithm="HS256",
    )
    return ReviewBatchSelectionPreview(
        matter_id=matter.id,
        name=selection.name,
        source_batch_id=selection.source_batch_id,
        document_count=len(selection.document_ids),
        documents=[document_search_labels(hits[document_id]) for document_id in selection.document_ids],
        preview_token=token,
        expires_at=expires_at,
    )


def _confirmed_batch_receipt(batch: ReviewBatch, claims: _PreviewClaims) -> ReviewBatchCreationReceipt:
    if (
        batch.created_by_user_id != claims.sub
        or batch.matter_id != claims.selection.matter_id
        or batch.selection_type != "EXPLICIT_DOCUMENTS"
        or batch.selection_definition.get("document_ids") != [str(value) for value in claims.selection.document_ids]
    ):
        raise HTTPException(status_code=409, detail="The preview conflicts with an existing review batch")
    return ReviewBatchCreationReceipt(batch_id=batch.id, status=batch.status)


def confirm_review_batch_creation(
    principal: Principal, confirmation: ReviewBatchConfirmation
) -> ReviewBatchCreationReceipt:
    settings = get_settings()
    try:
        claims = _PreviewClaims.model_validate(
            jwt.decode(
                confirmation.preview_token,
                settings.jwt_secret,
                algorithms=["HS256"],
                issuer=settings.jwt_issuer,
                audience=_preview_audience(settings),
                options={"require": ["exp", "sub", "jti"], "verify_exp": False},
            )
        )
    except (jwt.InvalidTokenError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail="Invalid review batch preview token") from exc
    if claims.sub != principal.user.id:
        raise HTTPException(status_code=403, detail="This review batch preview belongs to another user")

    db = principal.db
    selection = claims.selection
    matter = require_review_batch_matter(db, selection.matter_id, principal, "batch.create")
    require(db, principal, "document.view", ResourceRef.matter(matter.id))
    existing = db.get(ReviewBatch, claims.jti)
    if existing is not None:
        return _confirmed_batch_receipt(existing, claims)
    # Expiry prevents a new batch from a stale preview. A committed confirmation can still be replayed.
    if claims.exp <= utcnow():
        raise HTTPException(status_code=409, detail="Review batch preview expired. Preview the selection again.")

    _validate_selection(principal, selection)
    try:
        created = create_review_batch_from_selection(
            matter_id=matter.id,
            payload=ReviewBatchCreate(
                name=selection.name, selection_type="EXPLICIT_DOCUMENTS", document_ids=selection.document_ids
            ),
            principal=principal,
            db=db,
            settings=settings,
            batch_id=claims.jti,
        )
    except IntegrityError:
        # A concurrent confirmation can commit this batch before our insert reaches the primary key.
        db.rollback()
        existing = db.get(ReviewBatch, claims.jti)
        if existing is None:
            raise
        return _confirmed_batch_receipt(existing, claims)
    return ReviewBatchCreationReceipt(batch_id=created.id, status=created.status)
