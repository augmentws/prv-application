from uuid import UUID

from fastapi import HTTPException
from httpx import HTTPError, HTTPStatusError
from pydantic import BaseModel, ConfigDict, Field

from app.artifact_gateway import get_collection_item_analysis_input_snapshots, read_text_source
from app.authorization import ResourceRef, require
from app.config import get_settings
from app.dependencies import Principal
from app.models import ReviewBatchDocument
from app.review_batch_access import get_scoped_review_batch, require_batch_assignment
from app.routers.matter_imports import get_matter_document_for_view


class DocumentTextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matter_id: UUID
    document_id: UUID
    batch_id: UUID | None = Field(default=None, description="Preserve this review batch's scope when supplied.")


class DocumentTextResult(BaseModel):
    matter_id: UUID
    document_id: UUID
    batch_id: UUID | None
    source_artifact_id: UUID
    source_role: str
    source_sha256: str
    text: str
    truncated: bool


def read_document_text(principal: Principal, payload: DocumentTextRequest) -> DocumentTextResult:
    db = principal.db
    matter, document = get_matter_document_for_view(db, principal, payload.matter_id, payload.document_id)
    if payload.batch_id is not None:
        require(db, principal, "batch.review", ResourceRef.matter(matter.id))
        batch = get_scoped_review_batch(db, matter.id, payload.batch_id)
        require_batch_assignment(db, principal, batch)
        if batch.status != "READY":
            raise HTTPException(status_code=409, detail="Review batch is not ready")
        if db.get(ReviewBatchDocument, (batch.id, document.id)) is None:
            raise HTTPException(status_code=404, detail="Document is not in this review batch")

    settings = get_settings()
    scope = {"actor_user_id": principal.user.id, "tenant_id": matter.client.tenant_id, "client_id": matter.client_id}
    try:
        item = get_collection_item_analysis_input_snapshots(item_ids=[document.collection_item_id], **scope).get(
            document.collection_item_id
        )
        source = item.text_source if item else None
        if item is None or source is None:
            raise HTTPException(status_code=404, detail="Document has no readable text source")
        if source.byte_length > settings.search_body_text_max_bytes:
            raise HTTPException(status_code=413, detail="Document text source exceeds the configured text size limit")
        text = read_text_source(source, record_type=item.record_type, **scope)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Document text source is not available to this matter") from exc
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(
            status_code=409, detail="Document text source is unavailable or could not be verified"
        ) from exc
    except HTTPStatusError as exc:
        if exc.response.status_code == 403:
            raise HTTPException(status_code=403, detail="Document text source is not available to this matter") from exc
        if exc.response.status_code in {404, 409}:
            raise HTTPException(status_code=409, detail="Document text source is unavailable") from exc
        raise HTTPException(status_code=503, detail="Document text is temporarily unavailable") from exc
    except HTTPError as exc:
        raise HTTPException(status_code=503, detail="Document text is temporarily unavailable") from exc

    if text is None:
        raise HTTPException(status_code=404, detail="Document text source contains no readable text")
    limit = settings.agent_batch_chat_document_max_characters
    return DocumentTextResult(
        matter_id=matter.id,
        document_id=document.id,
        batch_id=payload.batch_id,
        source_artifact_id=source.artifact_id,
        source_role=source.role,
        source_sha256=source.content_hash,
        text=text[:limit],
        truncated=len(text) > limit,
    )
