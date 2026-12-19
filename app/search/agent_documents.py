from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.config import get_settings
from app.dependencies import Principal
from app.routers.review_batches import execute_authorized_review_batch_search
from app.routers.search import execute_authorized_matter_search
from app.schemas import MatterSearchFilter, MatterSearchHit, ReviewBatchSearchRequest, SearchMode

SEARCH_RESULT_WINDOW = 10_000
SEARCH_EXCERPT_LIMIT = 600
SEARCH_LABEL_LIMIT = 300
SEARCH_SOURCE_PATHS = ("metadata.control_number", "metadata.document_title", "original_filename", "email_subject")


class DocumentSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matter_id: UUID
    batch_id: UUID | None = Field(default=None, description="Limit the search to this review batch when supplied.")
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    search_mode: SearchMode = "KEYWORD"
    filters: list[MatterSearchFilter] = Field(default_factory=list, max_length=20)
    offset: int = Field(default=0, ge=0, lt=SEARCH_RESULT_WINDOW)
    limit: int = Field(default=10, ge=1, le=25)


class DocumentSearchLabels(BaseModel):
    document_id: UUID
    control_number: str | None
    document_title: str | None
    original_filename: str | None
    email_subject: str | None


class DocumentSearchResult(DocumentSearchLabels):
    score: float | None
    excerpt: str | None
    excerpt_field: str | None
    passage_id: str | None


class DocumentSearchPage(BaseModel):
    matter_id: UUID
    batch_id: UUID | None
    search_mode: SearchMode
    total: int
    timed_out: bool
    results: list[DocumentSearchResult]
    next_offset: int | None


def _label(value: object) -> str | None:
    return value[:SEARCH_LABEL_LIMIT] if isinstance(value, str) else None


def document_search_labels(hit: MatterSearchHit) -> DocumentSearchLabels:
    metadata = hit.fields.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    return DocumentSearchLabels(
        document_id=hit.document_id,
        control_number=_label(metadata.get("control_number")),
        document_title=_label(metadata.get("document_title")),
        original_filename=_label(hit.fields.get("original_filename")),
        email_subject=_label(hit.fields.get("email_subject")),
    )


def _document_result(hit: MatterSearchHit) -> DocumentSearchResult:
    excerpt = None
    excerpt_field = None
    passage_id = None
    if hit.best_passage and hit.best_passage.text.strip():
        excerpt = hit.best_passage.text[:SEARCH_EXCERPT_LIMIT]
        excerpt_field = "chunks.text"
        passage_id = hit.best_passage.chunk_id
    else:
        for field in dict.fromkeys(("body_text", *hit.highlights)):
            fragment = next((item for item in hit.highlights.get(field, []) if item.strip()), None)
            if fragment is not None:
                excerpt = fragment.replace("<mark>", "").replace("</mark>", "")[:SEARCH_EXCERPT_LIMIT]
                excerpt_field = field
                break
    return DocumentSearchResult(
        **document_search_labels(hit).model_dump(),
        score=hit.score,
        excerpt=excerpt,
        excerpt_field=excerpt_field,
        passage_id=passage_id,
    )


def search_documents(principal: Principal, payload: DocumentSearchRequest) -> DocumentSearchPage:
    settings = get_settings()
    size = min(payload.limit, SEARCH_RESULT_WINDOW - payload.offset)
    search = ReviewBatchSearchRequest(
        query=payload.query, search_mode=payload.search_mode, filters=payload.filters, offset=payload.offset, size=size
    )
    if payload.batch_id is None:
        result = execute_authorized_matter_search(
            payload.matter_id,
            search,
            principal=principal,
            db=principal.db,
            settings=settings,
            source_paths=SEARCH_SOURCE_PATHS,
        )
    else:
        result = execute_authorized_review_batch_search(
            payload.matter_id,
            payload.batch_id,
            search,
            principal=principal,
            db=principal.db,
            settings=settings,
            source_paths=SEARCH_SOURCE_PATHS,
        )
    hits = result.hits[:size]
    next_offset = payload.offset + len(hits)
    return DocumentSearchPage(
        matter_id=payload.matter_id,
        batch_id=payload.batch_id,
        search_mode=payload.search_mode,
        total=result.total,
        timed_out=result.timed_out,
        results=[_document_result(hit) for hit in hits],
        next_offset=(
            next_offset
            if hits and not result.timed_out and next_offset < min(result.total, SEARCH_RESULT_WINDOW)
            else None
        ),
    )
