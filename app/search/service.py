import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.artifact_gateway import (
    SearchItemSnapshot,
    get_email_participant_snapshots,
    get_search_item_snapshot,
    load_current_chunk_artifacts,
)
from app.config import Settings, get_settings
from app.database import SessionLocal
from app.database_work import worker_database_slot
from app.document_metadata import current_metadata_values, event_value
from app.email_domains import extract_email_domains
from app.embeddings.configuration import canonical_hash, processing_configuration
from app.embeddings.parquet import read_chunk_set, read_vector_set
from app.fact_document_state import FACT_STATE_KEY, cited_document_ids, document_fact_states
from app.metadata_hierarchy import hierarchy_entries, is_hierarchical_field
from app.models import (
    BatchTopic,
    BatchTopicAssignment,
    BatchTopicTaxonomy,
    Custodian,
    DocumentMetadataCurrent,
    Matter,
    MatterDefinitionAssessmentRun,
    MatterDocument,
    MatterDocumentImportJob,
    MatterEmbeddingBatch,
    MatterEmbeddingJob,
    MatterSearchExportJob,
    MatterTopicBatch,
    MatterTopicJob,
    MetadataDefinition,
    ReviewBatch,
    ReviewBatchDocument,
    ReviewBatchRunValue,
    ReviewBatchSearchCodingProjection,
    ReviewBatchSearchCodingRun,
    SearchIndexGeneration,
    SearchProjectionOperation,
)
from app.search.client import OpenSearchBulkError, OpenSearchClient, is_retryable_opensearch_error
from app.search.coding_provenance import coded_by_tokens, coded_by_tokens_for_documents
from app.search.mappings import compile_document_index, schema_hash
from app.search.schema import SearchReindexRequired, plan_schema_change
from artifact_service.document_identifiers import document_identifier, metadata_value
from embedding_service.config import get_embedding_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DocumentProjectionFailure:
    document_id: str
    error_type: str
    error_message: str

    def as_dict(self) -> dict[str, str]:
        return {
            "document_id": self.document_id,
            "error_type": self.error_type,
            "error_message": self.error_message,
        }


@dataclass(frozen=True)
class BulkProjectionResult:
    indexed_count: int
    failures: tuple[DocumentProjectionFailure, ...] = ()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _save_rebuild_progress(
    operation_id: uuid.UUID | None,
    *,
    phase: str,
    processed_documents: int,
    total_documents: int,
    index_name: str | None = None,
    indexed_documents: int | None = None,
    failed_documents: int = 0,
    failure_samples: list[dict[str, str]] | None = None,
) -> None:
    if operation_id is None:
        return
    try:
        with SessionLocal() as progress_db:
            operation = progress_db.get(SearchProjectionOperation, operation_id)
            if operation is None:
                return
            now = utcnow()
            prior = operation.payload.get("progress")
            prior = prior if isinstance(prior, dict) else {}
            documents_per_second = prior.get("documents_per_second")
            if not isinstance(documents_per_second, (int, float)) or documents_per_second <= 0:
                documents_per_second = None
            prior_processed = prior.get("processed_documents")
            prior_updated_at = prior.get("updated_at")
            if (
                isinstance(prior_processed, int)
                and processed_documents > prior_processed
                and isinstance(prior_updated_at, str)
            ):
                try:
                    prior_time = datetime.fromisoformat(prior_updated_at.replace("Z", "+00:00"))
                    elapsed = (now - prior_time).total_seconds()
                    if elapsed > 0:
                        instantaneous_rate = (processed_documents - prior_processed) / elapsed
                        documents_per_second = (
                            instantaneous_rate
                            if documents_per_second is None
                            else (documents_per_second * 0.7) + (instantaneous_rate * 0.3)
                        )
                except ValueError:
                    pass
            estimated_completion_at = None
            if documents_per_second and total_documents > processed_documents:
                remaining_seconds = (total_documents - processed_documents) / documents_per_second
                estimated_completion_at = (now + timedelta(seconds=remaining_seconds)).isoformat()
            elif total_documents and processed_documents >= total_documents:
                estimated_completion_at = now.isoformat()
            operation.payload = {
                **operation.payload,
                "progress": {
                    "phase": phase,
                    "processed_documents": processed_documents,
                    "total_documents": total_documents,
                    "indexed_documents": indexed_documents if indexed_documents is not None else processed_documents,
                    "failed_documents": failed_documents,
                    "failure_samples": failure_samples or [],
                    "index_name": index_name,
                    "documents_per_second": documents_per_second,
                    "estimated_completion_at": estimated_completion_at,
                    "updated_at": now.isoformat(),
                },
            }
            progress_db.commit()
    except Exception:
        logger.warning(
            "Could not persist search rebuild progress operation_id=%s phase=%s",
            operation_id,
            phase,
            exc_info=True,
        )


def document_alias(settings: Settings, matter_id: uuid.UUID) -> str:
    return f"{settings.opensearch_index_prefix}-matter-{matter_id.hex}-documents"


def document_index_name(settings: Settings, matter_id: uuid.UUID, generation: int) -> str:
    return f"{document_alias(settings, matter_id)}-v{generation:06d}"


def _metadata_lookup(snapshot: SearchItemSnapshot, *keys: str) -> Any:
    return metadata_value(snapshot.raw_metadata, snapshot.unmapped_metadata, *keys)


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    return value


def _index_metadata_value(value: Any, definition: MetadataDefinition) -> Any:
    serialized = _json_value(value)
    if not definition.normalize_to_lowercase:
        return serialized
    if isinstance(serialized, str):
        return serialized.lower()
    if isinstance(serialized, list):
        return [item.lower() if isinstance(item, str) else item for item in serialized]
    return serialized


def batch_coding_projection_value(
    value: ReviewBatchRunValue,
    definition: MetadataDefinition,
    *,
    batch_id: uuid.UUID,
) -> dict[str, Any] | None:
    if definition.type == "JSON":
        return None
    raw_value = _index_metadata_value(event_value(value), definition)
    projected: dict[str, Any] = {
        "batch_id": str(batch_id),
        "run_id": str(value.review_batch_run_id),
        "field_id": str(definition.id),
        "field_key": definition.key,
        "value_type": definition.type,
        "confidence": value.confidence,
        "confidence_kind": value.confidence_kind,
        "question_key": value.question_key,
    }
    slot = {
        "TEXT": "value_text",
        "LONG_TEXT": "value_text",
        "ENUM": "value_keyword",
        "INTEGER": "value_long",
        "DECIMAL": "value_double",
        "BOOLEAN": "value_boolean",
        "DATE": "value_date",
        "DATETIME": "value_datetime",
    }[definition.type]
    projected[slot] = raw_value
    return {key: item for key, item in projected.items() if item is not None}


_UNRESOLVED = object()


def build_document_projection(
    db: Session,
    document: MatterDocument,
    definitions: list[MetadataDefinition],
    *,
    batch_ids: list[uuid.UUID] | None = None,
    batch_topics: list[dict[str, str]] | None = None,
    batch_coding: list[dict[str, Any]] | None = None,
    coded_by: list[str] | None = None,
    fact_state: str | None | object = _UNRESOLVED,
) -> dict[str, Any]:
    matter = db.get(Matter, document.matter_id)
    if matter is None:
        raise ValueError("Matter not found")
    import_job = db.get(MatterDocumentImportJob, document.added_by_import_job_id)
    if import_job is None:
        raise ValueError("Matter document import job not found")
    tenant_id = matter.client.tenant_id
    client_id = matter.client_id
    actor_user_id = import_job.created_by_user_id
    # Snapshot resolution is an Artifact API/S3 operation in split mode. Make
    # the relational lookup durable and release its connection first.
    db.commit()
    snapshot = get_search_item_snapshot(
        collection_item_id=document.collection_item_id,
        actor_user_id=actor_user_id,
        tenant_id=tenant_id,
        client_id=client_id,
    )
    custodian_names = list(
        db.scalars(
            select(Custodian.display_name)
            .where(Custodian.id.in_(snapshot.custodian_ids))
            .order_by(Custodian.display_name)
        )
    )
    recipients = snapshot.email_recipients
    resolved_fact_state = (
        document_fact_states(db, [document.id])[document.id] if fact_state is _UNRESOLVED else fact_state
    )
    metadata_values = current_metadata_values(db, document.id, definitions)
    resolved_coded_by = coded_by if coded_by is not None else coded_by_tokens(db, document.id)
    values: dict[str, Any] = {
        "control_number": document_identifier(
            snapshot.source_item_id,
            snapshot.raw_metadata,
            snapshot.unmapped_metadata,
        ),
        "original_filename": snapshot.original_filename,
        "document_title": _metadata_lookup(snapshot, "DOCTITLE", "DOCUMENT_TITLE"),
        "family_id": str(snapshot.family_id) if snapshot.family_id else None,
        "parent_id": snapshot.parent_identifier,
        "child_id": snapshot.child_identifiers,
        "custodian": [str(value) for value in snapshot.custodian_ids],
        "source_path": snapshot.original_source_path,
        "email_from": snapshot.email_sender,
        "email_to": recipients["TO"],
        "email_cc": recipients["CC"],
        "email_bcc": recipients["BCC"],
        "email_domain": extract_email_domains(snapshot.email_sender, recipients),
        "email_subject": snapshot.email_subject,
        "email_sent_at": snapshot.email_sent_at,
        "email_received_at": snapshot.email_received_at,
        "file_extension": snapshot.original_extension,
        "file_size": snapshot.native_byte_length,
        "page_count": snapshot.page_count,
        "md5_hash": _metadata_lookup(snapshot, "MD5", "MD5_HASH"),
        "sha256_hash": snapshot.native_sha256,
        "source_created_at": snapshot.source_created_at,
        "source_modified_at": snapshot.source_modified_at,
        "file_date": snapshot.file_date,
        # Derived from the Core fact ledger; absent when no live fact cites the document.
        "fact_state": resolved_fact_state,
    }
    values.update(metadata_values)
    indexed_values = {
        definition.key: _index_metadata_value(
            values.get(definition.key, _metadata_lookup(snapshot, definition.key)),
            definition,
        )
        for definition in definitions
        if definition.status == "ACTIVE"
    }
    searchable_metadata = {
        definition.key: indexed_values[definition.key]
        for definition in definitions
        if definition.status == "ACTIVE" and definition.searchable
    }
    projected_hierarchy_facets = hierarchy_entries(definitions, searchable_metadata)
    embedding_settings = get_embedding_settings()
    processing = processing_configuration(get_settings(), embedding_settings)
    configuration_hash = canonical_hash(processing)
    # Chunk and vector artifacts are remote object reads. All relational input
    # needed below has already been materialized into plain values.
    db.commit()
    chunk_artifacts = load_current_chunk_artifacts(
        collection_item_id=document.collection_item_id,
        configuration_hash=configuration_hash,
        compatible_embedding=processing["embedding"],
        actor_user_id=actor_user_id,
        tenant_id=tenant_id,
        client_id=client_id,
    )
    chunks: list[dict[str, Any]] = []
    if chunk_artifacts is not None:
        chunk_set, vector_set = chunk_artifacts
        text_chunks = read_chunk_set(chunk_set)
        vectors = read_vector_set(vector_set, dimensions=embedding_settings.dimensions)
        chunks = [
            {
                "chunk_id": chunk.chunk_id,
                "ordinal": chunk.ordinal,
                "char_start": chunk.char_start,
                "char_end": chunk.char_end,
                "text": chunk.text,
                "embedding": vectors[chunk.chunk_id],
            }
            for chunk in text_chunks
            if chunk.chunk_id in vectors
        ]
    projection: dict[str, Any] = {
        "document_id": str(document.id),
        "tenant_id": str(tenant_id),
        "client_id": str(client_id),
        "matter_id": str(matter.id),
        "source_collection_id": str(document.source_collection_id),
        "collection_item_id": str(document.collection_item_id),
        "batch_ids": [str(value) for value in (batch_ids or [])],
        "batch_topics": batch_topics or [],
        "batch_coding": batch_coding or [],
        "coded_by": resolved_coded_by,
        "created_at": document.created_at.isoformat(),
        "record_type": snapshot.record_type,
        "processing_status": snapshot.processing_status,
        "original_filename": snapshot.original_filename,
        "source_path": snapshot.original_source_path,
        "family_id": str(snapshot.family_id) if snapshot.family_id else None,
        "custodian_ids": [str(value) for value in snapshot.custodian_ids],
        "custodian_names": custodian_names,
        "email_from": indexed_values.get("email_from", snapshot.email_sender),
        "email_to": indexed_values.get("email_to", recipients["TO"]),
        "email_cc": indexed_values.get("email_cc", recipients["CC"]),
        "email_bcc": indexed_values.get("email_bcc", recipients["BCC"]),
        "email_subject": snapshot.email_subject,
        "body_text": snapshot.body_text,
        "chunks": chunks,
        "metadata": searchable_metadata,
    }
    if any(
        is_hierarchical_field(definition)
        for definition in definitions
        if definition.status == "ACTIVE" and definition.searchable
    ):
        projection["hierarchy_facets"] = projected_hierarchy_facets
    return projection


class SearchIndexManager:
    def __init__(self, db: Session, client: OpenSearchClient, settings: Settings) -> None:
        self.db = db
        self.client = client
        self.settings = settings
        self._last_rebuild_failures: list[DocumentProjectionFailure] = []
        self._last_rebuild_failure_count = 0

    def active(self, matter_id: uuid.UUID) -> SearchIndexGeneration | None:
        return self.db.scalar(
            select(SearchIndexGeneration).where(
                SearchIndexGeneration.matter_id == matter_id,
                SearchIndexGeneration.status == "ACTIVE",
            )
        )

    def _lock_matter_search(self, matter_id: uuid.UUID) -> None:
        """Serialize search work per matter without locking the domain matter row."""

        bind = self.db.get_bind()
        if bind.dialect.name != "postgresql":
            return
        lock_key = matter_id.int & ((1 << 63) - 1)
        self.db.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key})

    def _activate_alias(self, generation: SearchIndexGeneration) -> None:
        current_indices = self.client.alias_indices(generation.alias_name)
        if current_indices == [generation.index_name]:
            return
        actions = [{"remove": {"index": index_name, "alias": generation.alias_name}} for index_name in current_indices]
        actions.append({"add": {"index": generation.index_name, "alias": generation.alias_name}})
        self.client.update_aliases(actions)

    def _cleanup_obsolete_generations(self, active: SearchIndexGeneration) -> None:
        """Remove non-active physical indexes first, then their tracking rows."""

        try:
            generations = list(
                self.db.scalars(
                    select(SearchIndexGeneration).where(
                        SearchIndexGeneration.matter_id == active.matter_id,
                        SearchIndexGeneration.id != active.id,
                    )
                )
            )
            pinned_generation_ids = set(
                self.db.scalars(
                    select(MatterDefinitionAssessmentRun.search_index_generation_id).where(
                        MatterDefinitionAssessmentRun.matter_id == active.matter_id,
                        MatterDefinitionAssessmentRun.search_index_generation_id.is_not(None),
                        MatterDefinitionAssessmentRun.status.not_in(
                            ["COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED", "CANCELED"]
                        ),
                    )
                )
            )
            pinned_generation_ids.update(
                self.db.scalars(
                    select(MatterSearchExportJob.search_index_generation_id).where(
                        MatterSearchExportJob.matter_id == active.matter_id,
                        MatterSearchExportJob.search_index_generation_id.is_not(None),
                        or_(
                            MatterSearchExportJob.status.in_(["QUEUED", "RUNNING"]),
                            and_(
                                or_(
                                    and_(
                                        MatterSearchExportJob.status == "FAILED",
                                        MatterSearchExportJob.failure_retriable.is_(True),
                                    ),
                                    MatterSearchExportJob.status == "CANCELED",
                                ),
                                MatterSearchExportJob.retry_until > utcnow(),
                            ),
                        ),
                    )
                )
            )
            pinned_index_names = {
                generation.index_name for generation in generations if generation.id in pinned_generation_ids
            }
            physical_indices = set(self.client.resolve_indices(f"{active.alias_name}-v*"))
            physical_indices.update(generation.index_name for generation in generations)
            for index_name in sorted(physical_indices):
                if index_name != active.index_name and index_name not in pinned_index_names:
                    self.client.delete_index(index_name)
            generation_by_id = {generation.id: generation for generation in generations}
            batches = list(
                self.db.scalars(select(ReviewBatch).where(ReviewBatch.search_index_generation_id.in_(generation_by_id)))
            )
            for batch in batches:
                generation = generation_by_id[batch.search_index_generation_id]
                if "search_index_generation" not in batch.selection_definition:
                    batch.selection_definition = {
                        **batch.selection_definition,
                        "search_index_generation": {
                            "generation": generation.generation,
                            "index_name": generation.index_name,
                            "schema_hash": generation.schema_hash,
                            "activated_at": generation.activated_at.isoformat() if generation.activated_at else None,
                        },
                    }
            for generation in generations:
                if generation.id not in pinned_generation_ids:
                    self.db.delete(generation)
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.exception(
                "Search generation cleanup failed matter_id=%s active_index=%s",
                active.matter_id,
                active.index_name,
            )

    def _resolve_superseded_schema_operations(
        self,
        generation: SearchIndexGeneration,
        *,
        exclude_operation_id: uuid.UUID | None = None,
    ) -> int:
        """Complete schema confirmations satisfied by a newer full rebuild."""

        resolved_at = generation.activated_at
        if resolved_at is None:
            return 0
        statement = select(SearchProjectionOperation).where(
            SearchProjectionOperation.matter_id == generation.matter_id,
            SearchProjectionOperation.status == "AWAITING_USER",
            SearchProjectionOperation.updated_at <= resolved_at,
        )
        if exclude_operation_id is not None:
            statement = statement.where(SearchProjectionOperation.id != exclude_operation_id)
        pending_operations = list(self.db.scalars(statement))
        resolved_count = 0
        for pending in pending_operations:
            schema_change = pending.payload.get("schema_change")
            if not isinstance(schema_change, dict) or schema_change.get("action") != "REINDEX_REQUIRED":
                continue
            pending.status = "COMPLETED"
            pending.completed_at = resolved_at
            pending.error_message = None
            pending.payload = {
                **pending.payload,
                "schema_change_resolution": {
                    "kind": "SUPERSEDED_BY_REBUILD",
                    "search_index_generation_id": str(generation.id),
                    "generation": generation.generation,
                    "schema_hash": generation.schema_hash,
                    "resolved_at": resolved_at.isoformat(),
                },
            }
            resolved_count += 1
        return resolved_count

    def ensure(
        self,
        matter_id: uuid.UUID,
        *,
        force: bool = False,
        operation: SearchProjectionOperation | None = None,
    ) -> SearchIndexGeneration:
        self._lock_matter_search(matter_id)
        matter = self.db.get(Matter, matter_id)
        if matter is None:
            raise ValueError("Matter not found")
        definitions = list(
            self.db.scalars(
                select(MetadataDefinition)
                .where(MetadataDefinition.matter_id == matter_id, MetadataDefinition.status == "ACTIVE")
                .order_by(MetadataDefinition.key)
            )
        )
        index_body = compile_document_index(
            definitions,
            embedding_dimensions=get_embedding_settings().dimensions,
        )
        fingerprint = schema_hash(index_body)
        active = self.active(matter_id)
        if active is not None and active.schema_hash == fingerprint and not force:
            self._activate_alias(active)
            self._cleanup_obsolete_generations(active)
            return active

        if active is not None and not force:
            plan = plan_schema_change(active.schema_snapshot, index_body)
            if plan.action in {"NO_CHANGE", "IN_PLACE"}:
                if plan.mapping_update:
                    self.client.update_mapping(active.index_name, plan.mapping_update)
                if plan.metadata_backfill_fields:
                    self._backfill_metadata_fields(
                        active.index_name,
                        matter,
                        definitions,
                        plan.metadata_backfill_fields,
                    )
                active.schema_hash = fingerprint
                active.schema_snapshot = index_body
                active.error_message = None
                self.db.commit()
                self._cleanup_obsolete_generations(active)
                logger.info(
                    "Applied search schema in place matter_id=%s index=%s reasons=%s",
                    matter_id,
                    active.index_name,
                    list(plan.reasons),
                )
                return active
            raise SearchReindexRequired(plan)

        latest = self.db.scalar(
            select(func.max(SearchIndexGeneration.generation)).where(SearchIndexGeneration.matter_id == matter_id)
        )
        generation_number = int(latest or 0) + 1
        index_name = document_index_name(self.settings, matter_id, generation_number)
        while self.client.index_exists(index_name):
            logger.warning(
                "Skipping orphaned search index matter_id=%s index=%s",
                matter_id,
                index_name,
            )
            generation_number += 1
            index_name = document_index_name(self.settings, matter_id, generation_number)
        generation = SearchIndexGeneration(
            matter_id=matter_id,
            generation=generation_number,
            index_name=index_name,
            alias_name=document_alias(self.settings, matter_id),
            schema_hash=fingerprint,
            status="CREATING",
            schema_snapshot=index_body,
        )
        self.db.add(generation)
        self.db.flush()
        total_documents = int(
            self.db.scalar(
                select(func.count()).select_from(MatterDocument).where(MatterDocument.matter_id == matter.id)
            )
            or 0
        )
        operation_id = operation.id if operation is not None else None
        try:
            _save_rebuild_progress(
                operation_id,
                phase="CREATING_INDEX",
                processed_documents=0,
                total_documents=total_documents,
                index_name=generation.index_name,
            )
            self.client.create_index(generation.index_name, index_body)
            count = self._index_all_documents(
                generation.index_name,
                matter,
                definitions,
                operation_id=operation_id,
                total_documents=total_documents,
            )
            failed_count = self._last_rebuild_failure_count
            if failed_count:
                generation.status = "READY_WITH_ERRORS"
                generation.document_count = count
                generation.error_message = (
                    f"Rebuild completed with {failed_count} document projection failure"
                    f"{'s' if failed_count != 1 else ''}; explicit promotion is required"
                )
                self.db.commit()
                _save_rebuild_progress(
                    operation_id,
                    phase="AWAITING_PROMOTION",
                    processed_documents=total_documents,
                    total_documents=total_documents,
                    index_name=generation.index_name,
                    indexed_documents=count,
                    failed_documents=failed_count,
                    failure_samples=[failure.as_dict() for failure in self._last_rebuild_failures[:100]],
                )
                return generation
            _save_rebuild_progress(
                operation_id,
                phase="ACTIVATING_ALIAS",
                processed_documents=total_documents,
                total_documents=total_documents,
                index_name=generation.index_name,
                indexed_documents=count,
                failed_documents=self._last_rebuild_failure_count,
                failure_samples=[failure.as_dict() for failure in self._last_rebuild_failures[:100]],
            )
            self._activate_alias(generation)
            if active is not None:
                active.status = "RETIRED"
                self.db.flush()
            generation.status = "ACTIVE"
            generation.document_count = count
            generation.error_message = None
            generation.activated_at = utcnow()
            # A rebuild sources every retained READY run from Postgres, so all
            # of those projections are current in the newly activated index.
            retained_batch_coding = list(
                self.db.scalars(
                    select(ReviewBatchSearchCodingProjection)
                    .join(
                        ReviewBatch,
                        ReviewBatch.id == ReviewBatchSearchCodingProjection.review_batch_id,
                    )
                    .where(
                        ReviewBatch.matter_id == matter.id,
                        ReviewBatchSearchCodingProjection.status == "READY",
                    )
                )
            )
            for retained_projection in retained_batch_coding:
                retained_projection.search_index_generation_id = generation.id
            resolved_schema_operation_count = self._resolve_superseded_schema_operations(
                generation,
                exclude_operation_id=operation_id,
            )
            self.db.commit()
            if resolved_schema_operation_count:
                logger.info(
                    "Resolved schema operations superseded by rebuild matter_id=%s generation=%s count=%s",
                    matter.id,
                    generation.generation,
                    resolved_schema_operation_count,
                )
            _save_rebuild_progress(
                operation_id,
                phase="CLEANING_UP",
                processed_documents=total_documents,
                total_documents=total_documents,
                index_name=generation.index_name,
                indexed_documents=count,
                failed_documents=self._last_rebuild_failure_count,
                failure_samples=[failure.as_dict() for failure in self._last_rebuild_failures[:100]],
            )
            self._cleanup_obsolete_generations(generation)
            _save_rebuild_progress(
                operation_id,
                phase="COMPLETED",
                processed_documents=total_documents,
                total_documents=total_documents,
                index_name=generation.index_name,
                indexed_documents=count,
                failed_documents=self._last_rebuild_failure_count,
                failure_samples=[failure.as_dict() for failure in self._last_rebuild_failures[:100]],
            )
            return generation
        except Exception as exc:
            if not self.db.is_active:
                self.db.rollback()
                raise
            generation.status = "FAILED"
            generation.error_message = str(exc)[:4000]
            self.db.commit()
            raise

    def promote_generation_with_errors(self, generation: SearchIndexGeneration) -> SearchIndexGeneration:
        self._lock_matter_search(generation.matter_id)
        if generation.status != "READY_WITH_ERRORS":
            raise ValueError("Search index generation is not awaiting promotion")
        if not self.client.index_exists(generation.index_name):
            raise ValueError("Search index generation is not present in OpenSearch")
        generation.document_count = self.client.count(generation.index_name)
        active = self.active(generation.matter_id)
        self._activate_alias(generation)
        if active is not None and active.id != generation.id:
            active.status = "RETIRED"
            self.db.flush()
        generation.status = "ACTIVE"
        generation.activated_at = utcnow()
        resolved_schema_operation_count = self._resolve_superseded_schema_operations(generation)
        self.db.commit()
        if resolved_schema_operation_count:
            logger.info(
                "Resolved schema operations after promoting search generation matter_id=%s generation=%s count=%s",
                generation.matter_id,
                generation.generation,
                resolved_schema_operation_count,
            )
        self._cleanup_obsolete_generations(generation)
        return generation

    def _index_all_documents(
        self,
        index_name: str,
        matter: Matter,
        definitions: list[MetadataDefinition],
        *,
        operation_id: uuid.UUID | None = None,
        total_documents: int | None = None,
    ) -> int:
        total = (
            total_documents
            if total_documents is not None
            else int(
                self.db.scalar(
                    select(func.count()).select_from(MatterDocument).where(MatterDocument.matter_id == matter.id)
                )
                or 0
            )
        )
        processed = 0
        indexed = 0
        failure_count = 0
        failure_samples: list[DocumentProjectionFailure] = []
        self._last_rebuild_failures = []
        self._last_rebuild_failure_count = 0
        last_created_at: datetime | None = None
        last_document_id: uuid.UUID | None = None
        while True:
            statement = select(MatterDocument).where(MatterDocument.matter_id == matter.id)
            if last_created_at is not None and last_document_id is not None:
                statement = statement.where(
                    or_(
                        MatterDocument.created_at > last_created_at,
                        and_(
                            MatterDocument.created_at == last_created_at,
                            MatterDocument.id > last_document_id,
                        ),
                    )
                )
            batch = list(
                self.db.scalars(
                    statement.order_by(MatterDocument.created_at, MatterDocument.id).limit(
                        self.settings.search_bulk_batch_size
                    )
                )
            )
            if not batch:
                break
            result = self._bulk_upsert(
                index_name,
                batch,
                definitions,
                continue_on_projection_error=True,
            )
            processed += len(batch)
            # Tests and extensions may provide a legacy no-result override.
            indexed += len(batch) if result is None else result.indexed_count
            if result is not None:
                failure_count += len(result.failures)
                remaining_sample_slots = 100 - len(failure_samples)
                if remaining_sample_slots > 0:
                    failure_samples.extend(result.failures[:remaining_sample_slots])
            _save_rebuild_progress(
                operation_id,
                phase="INDEXING_DOCUMENTS",
                processed_documents=processed,
                total_documents=total,
                indexed_documents=indexed,
                failed_documents=failure_count,
                failure_samples=[failure.as_dict() for failure in failure_samples],
                index_name=index_name,
            )
            last_created_at = batch[-1].created_at
            last_document_id = batch[-1].id
        _save_rebuild_progress(
            operation_id,
            phase="REFRESHING_INDEX",
            processed_documents=processed,
            total_documents=total,
            indexed_documents=indexed,
            failed_documents=failure_count,
            failure_samples=[failure.as_dict() for failure in failure_samples],
            index_name=index_name,
        )
        self.client.refresh(index_name)
        self._last_rebuild_failures = failure_samples
        self._last_rebuild_failure_count = failure_count
        return indexed

    def _backfill_metadata_fields(
        self,
        index_name: str,
        matter: Matter,
        definitions: list[MetadataDefinition],
        field_keys: tuple[str, ...],
    ) -> int:
        definition_ids = [definition.id for definition in definitions if definition.key in field_keys]
        if not definition_ids:
            return 0
        document_ids = list(
            self.db.scalars(
                select(DocumentMetadataCurrent.matter_document_id)
                .where(
                    DocumentMetadataCurrent.matter_id == matter.id,
                    DocumentMetadataCurrent.metadata_definition_id.in_(definition_ids),
                )
                .distinct()
            )
        )
        if not document_ids:
            return 0
        documents = list(
            self.db.scalars(
                select(MatterDocument)
                .where(
                    MatterDocument.matter_id == matter.id,
                    MatterDocument.id.in_(document_ids),
                )
                .order_by(MatterDocument.id)
            )
        )
        self._bulk_upsert(index_name, documents, definitions)
        self.client.refresh(index_name)
        return len(documents)

    def backfill_requested_metadata_fields(
        self,
        index_name: str,
        matter: Matter,
        definitions: list[MetadataDefinition],
        field_keys: tuple[str, ...],
        *,
        operation: SearchProjectionOperation,
        page_size: int = 500,
    ) -> int:
        """Partially update every matter document for an explicit system-field refresh.

        System-derived values do not have ``DocumentMetadataCurrent`` rows, so
        the ordinary additive-field optimization cannot identify their source
        documents. This bounded keyset scan is resumable through the operation
        payload and intentionally covers documents whose derived value is empty.
        """

        known_keys = {definition.key for definition in definitions if definition.status == "ACTIVE"}
        requested_keys = tuple(key for key in field_keys if key in known_keys)
        if not requested_keys:
            return 0
        unsupported_keys = set(requested_keys) - {"email_domain", FACT_STATE_KEY}
        if unsupported_keys:
            raise ValueError(
                "Explicit system metadata backfill is not implemented for: " + ", ".join(sorted(unsupported_keys))
            )
        fact_state_updated = 0
        if FACT_STATE_KEY in requested_keys:
            fact_state_updated = self._backfill_fact_state(index_name, matter, page_size=page_size)
        if "email_domain" not in requested_keys:
            self.client.refresh(index_name)
            return fact_state_updated
        total = int(
            self.db.scalar(
                select(func.count()).select_from(MatterDocument).where(MatterDocument.matter_id == matter.id)
            )
            or 0
        )
        processed = int(operation.payload.get("metadata_backfill_processed", 0) or 0)
        last_created_at_raw = operation.payload.get("metadata_backfill_last_created_at")
        last_document_id_raw = operation.payload.get("metadata_backfill_last_document_id")
        last_created_at = (
            datetime.fromisoformat(last_created_at_raw.replace("Z", "+00:00"))
            if isinstance(last_created_at_raw, str)
            else None
        )
        last_document_id = uuid.UUID(last_document_id_raw) if isinstance(last_document_id_raw, str) else None
        operation.payload = {
            **operation.payload,
            "metadata_backfill_fields": list(requested_keys),
            "metadata_backfill_processed": processed,
            "metadata_backfill_total": total,
            "progress": {
                "phase": "UPDATING_EMAIL_DOMAINS",
                "processed_documents": processed,
                "total_documents": total,
                "updated_at": utcnow().isoformat(),
            },
        }
        self.db.commit()

        while True:
            statement = (
                select(MatterDocument)
                .where(MatterDocument.matter_id == matter.id)
                .order_by(MatterDocument.created_at, MatterDocument.id)
                .limit(page_size)
            )
            if last_created_at is not None and last_document_id is not None:
                statement = statement.where(
                    or_(
                        MatterDocument.created_at > last_created_at,
                        and_(
                            MatterDocument.created_at == last_created_at,
                            MatterDocument.id > last_document_id,
                        ),
                    )
                )
            documents = list(self.db.scalars(statement))
            if not documents:
                break
            if operation.created_by_user_id is None:
                raise ValueError("Email Domain updates require an initiating user")
            snapshots = get_email_participant_snapshots(
                collection_item_ids=[document.collection_item_id for document in documents],
                actor_user_id=operation.created_by_user_id,
                tenant_id=matter.client.tenant_id,
                client_id=matter.client_id,
            )
            self.client.bulk(
                index_name,
                (
                    (
                        "update",
                        str(document.id),
                        {
                            "doc": {
                                "metadata": {
                                    "email_domain": extract_email_domains(
                                        snapshots[document.collection_item_id].sender,
                                        snapshots[document.collection_item_id].recipients,
                                    )
                                }
                            }
                        },
                    )
                    for document in documents
                ),
            )
            processed += len(documents)
            last_created_at = documents[-1].created_at
            last_document_id = documents[-1].id
            operation.payload = {
                **operation.payload,
                "metadata_backfill_fields": list(requested_keys),
                "metadata_backfill_processed": processed,
                "metadata_backfill_total": total,
                "metadata_backfill_last_created_at": last_created_at.isoformat(),
                "metadata_backfill_last_document_id": str(last_document_id),
                "progress": {
                    "phase": "UPDATING_EMAIL_DOMAINS",
                    "processed_documents": processed,
                    "total_documents": total,
                    "updated_at": utcnow().isoformat(),
                },
            }
            self.db.commit()
        self.client.refresh(index_name)
        return processed

    def _backfill_fact_state(self, index_name: str, matter: Matter, *, page_size: int) -> int:
        """Project ``fact_state`` onto the documents facts cite; every other document correctly has no value."""

        document_ids = cited_document_ids(self.db, matter.id)
        for start in range(0, len(document_ids), page_size):
            page = document_ids[start : start + page_size]
            states = document_fact_states(self.db, page)
            self.client.bulk(
                index_name,
                (
                    ("update", str(document_id), {"doc": {"metadata": {FACT_STATE_KEY: states[document_id]}}})
                    for document_id in page
                ),
            )
        return len(document_ids)

    def upsert_documents(
        self,
        matter_id: uuid.UUID,
        document_ids: list[uuid.UUID],
        *,
        operation: SearchProjectionOperation | None = None,
    ) -> int:
        """Project an explicit document scope with durable page checkpoints."""

        generation = self.ensure(matter_id)
        definitions = list(
            self.db.scalars(
                select(MetadataDefinition).where(
                    MetadataDefinition.matter_id == matter_id,
                    MetadataDefinition.status == "ACTIVE",
                )
            )
        )
        checkpoint = 0
        retry_document_ids: list[uuid.UUID] = []
        if operation is not None:
            raw_checkpoint = operation.payload.get("next_document_offset", 0)
            if isinstance(raw_checkpoint, int) and raw_checkpoint >= 0:
                checkpoint = min(raw_checkpoint, len(document_ids))
            raw_retry_ids = operation.payload.get("retry_document_ids", [])
            if isinstance(raw_retry_ids, list):
                retry_document_ids = [uuid.UUID(value) for value in raw_retry_ids]

        def save_progress(*, next_offset: int, failed_ids: list[str] | None = None) -> None:
            if operation is None:
                return
            operation.payload = {
                **operation.payload,
                "next_document_offset": next_offset,
                "retry_document_ids": failed_ids or [],
                "progress": {
                    "phase": "PROJECTING_DOCUMENTS",
                    "processed_documents": next_offset,
                    "total_documents": len(document_ids),
                    "updated_at": utcnow().isoformat(),
                },
            }
            self.db.commit()

        def project_page(page_ids: list[uuid.UUID], *, next_offset: int) -> None:
            documents_by_id = {
                document.id: document
                for document in self.db.scalars(
                    select(MatterDocument).where(
                        MatterDocument.matter_id == matter_id,
                        MatterDocument.id.in_(page_ids),
                    )
                )
            }
            documents = [documents_by_id[document_id] for document_id in page_ids if document_id in documents_by_id]
            try:
                self._bulk_upsert(generation.index_name, documents, definitions)
            except OpenSearchBulkError as exc:
                # A bulk request can apply some items before reporting a failure.
                # Advance the source cursor and retain only rejected IDs for retry.
                failed_ids = exc.failed_document_ids or [str(value) for value in page_ids]
                save_progress(next_offset=next_offset, failed_ids=failed_ids)
                raise
            save_progress(next_offset=next_offset)

        if retry_document_ids:
            project_page(retry_document_ids, next_offset=checkpoint)

        batch_size = self.settings.search_bulk_batch_size
        for offset in range(checkpoint, len(document_ids), batch_size):
            page_ids = document_ids[offset : offset + batch_size]
            project_page(page_ids, next_offset=offset + len(page_ids))

        self.client.refresh(generation.index_name)
        generation.document_count = self.client.count(generation.index_name)
        self.db.commit()
        return len(document_ids)

    def upsert_metadata_fields(
        self,
        matter_id: uuid.UUID,
        document_ids: list[uuid.UUID],
        definition_ids: list[uuid.UUID],
        *,
        operation: SearchProjectionOperation | None = None,
    ) -> int:
        """Project only changed matter metadata fields and coding provenance."""

        document_ids = list(dict.fromkeys(document_ids))
        definition_ids = list(dict.fromkeys(definition_ids))
        generation = self.ensure(matter_id)
        definitions = list(
            self.db.scalars(
                select(MetadataDefinition).where(
                    MetadataDefinition.matter_id == matter_id,
                    MetadataDefinition.id.in_(definition_ids),
                    MetadataDefinition.status == "ACTIVE",
                    MetadataDefinition.searchable.is_(True),
                ).order_by(MetadataDefinition.key, MetadataDefinition.id)
            )
        )
        definitions_by_id = {definition.id: definition for definition in definitions}
        missing_definition_ids = set(definition_ids) - set(definitions_by_id)
        if missing_definition_ids:
            raise ValueError(
                "Matter metadata projection references inactive, non-searchable, or missing fields: "
                + ", ".join(sorted(str(value) for value in missing_definition_ids))
            )

        checkpoint = 0
        retry_document_ids: list[uuid.UUID] = []
        if operation is not None:
            raw_checkpoint = operation.payload.get("next_document_offset", 0)
            if isinstance(raw_checkpoint, int) and raw_checkpoint >= 0:
                checkpoint = min(raw_checkpoint, len(document_ids))
            raw_retry_ids = operation.payload.get("retry_document_ids", [])
            if isinstance(raw_retry_ids, list):
                retry_document_ids = [uuid.UUID(value) for value in raw_retry_ids]

        def save_progress(
            *,
            next_offset: int,
            failed_ids: list[str] | None = None,
            skipped_failures: list[DocumentProjectionFailure] | None = None,
        ) -> None:
            if operation is None:
                return
            existing_skips = operation.payload.get("skipped_documents", [])
            skips_by_document = {
                str(value["document_id"]): value
                for value in existing_skips
                if isinstance(value, dict) and value.get("document_id")
            }
            for failure in skipped_failures or []:
                skips_by_document[failure.document_id] = failure.as_dict()
            operation.payload = {
                **operation.payload,
                "next_document_offset": next_offset,
                "retry_document_ids": failed_ids or [],
                "skipped_documents": list(skips_by_document.values()),
                "progress": {
                    "phase": "PROJECTING_MATTER_CODING",
                    "processed_documents": next_offset,
                    "total_documents": len(document_ids),
                    "updated_at": utcnow().isoformat(),
                },
            }
            self.db.commit()

        def project_page(page_ids: list[uuid.UUID], *, next_offset: int) -> None:
            rows_by_document_definition: dict[
                tuple[uuid.UUID, uuid.UUID], list[DocumentMetadataCurrent]
            ] = {}
            rows = self.db.scalars(
                select(DocumentMetadataCurrent)
                .where(
                    DocumentMetadataCurrent.matter_document_id.in_(page_ids),
                    DocumentMetadataCurrent.metadata_definition_id.in_(definitions_by_id),
                )
                .order_by(
                    DocumentMetadataCurrent.matter_document_id,
                    DocumentMetadataCurrent.metadata_definition_id,
                    DocumentMetadataCurrent.value_ordinal,
                )
            )
            for row in rows:
                rows_by_document_definition.setdefault(
                    (row.matter_document_id, row.metadata_definition_id), []
                ).append(row)
            coding_actors = coded_by_tokens_for_documents(self.db, page_ids)
            hierarchical_definitions = [
                definition for definition in definitions if is_hierarchical_field(definition)
            ]
            fact_states = (
                document_fact_states(self.db, page_ids)
                if any(definition.key == FACT_STATE_KEY for definition in definitions)
                else {}
            )
            operations: list[tuple[str, str, dict[str, Any]]] = []
            for document_id in page_ids:
                metadata: dict[str, Any] = {}
                for definition in definitions:
                    definition_rows = rows_by_document_definition.get((document_id, definition.id), [])
                    if definition.key == FACT_STATE_KEY:
                        raw_value: Any = fact_states.get(document_id)
                    elif not definition_rows or definition_rows[0].resolution_state == "EMPTY":
                        raw_value = [] if definition.cardinality == "MULTIPLE" else None
                    elif definition_rows[0].resolution_state == "VALUE":
                        resolved = [event_value(row) for row in definition_rows]
                        raw_value = resolved if definition.cardinality == "MULTIPLE" else resolved[0]
                    else:
                        raw_value = [] if definition.cardinality == "MULTIPLE" else None
                    metadata[definition.key] = _index_metadata_value(raw_value, definition)

                if hierarchical_definitions:
                    operations.append(
                        (
                            "update",
                            str(document_id),
                            {
                                "script": {
                                    "lang": "painless",
                                    "source": (
                                        "if (ctx._source.metadata == null) { ctx._source.metadata = new HashMap(); } "
                                        "for (entry in params.metadata.entrySet()) { "
                                        "ctx._source.metadata[entry.getKey()] = entry.getValue(); } "
                                        "ctx._source.coded_by = params.coded_by; "
                                        "ArrayList retained = new ArrayList(); "
                                        "if (ctx._source.hierarchy_facets != null) { "
                                        "for (item in ctx._source.hierarchy_facets) { "
                                        "if (!params.field_keys.contains(item.field)) { retained.add(item); } } } "
                                        "retained.addAll(params.hierarchy_facets); "
                                        "ctx._source.hierarchy_facets = retained;"
                                    ),
                                    "params": {
                                        "metadata": metadata,
                                        "coded_by": coding_actors[document_id],
                                        "field_keys": [definition.key for definition in hierarchical_definitions],
                                        "hierarchy_facets": hierarchy_entries(
                                            hierarchical_definitions,
                                            metadata,
                                        ),
                                    },
                                }
                            },
                        )
                    )
                else:
                    operations.append(
                        (
                            "update",
                            str(document_id),
                            {
                                "doc": {
                                    "metadata": metadata,
                                    "coded_by": coding_actors[document_id],
                                }
                            },
                        )
                    )
            self.db.commit()
            try:
                self.client.bulk(generation.index_name, operations)
            except OpenSearchBulkError as exc:
                if is_retryable_opensearch_error(exc):
                    save_progress(
                        next_offset=next_offset,
                        failed_ids=exc.failed_document_ids or [str(value) for value in page_ids],
                    )
                    raise
                failed_document_ids = exc.failed_document_ids or [str(value) for value in page_ids]
                failures = [
                    DocumentProjectionFailure(
                        document_id=document_id,
                        error_type="OpenSearchFieldProjectionFailure",
                        error_message=str(exc)[:1000],
                    )
                    for document_id in failed_document_ids
                ]
                save_progress(next_offset=next_offset, skipped_failures=failures)
                return
            save_progress(next_offset=next_offset)

        if retry_document_ids:
            project_page(retry_document_ids, next_offset=checkpoint)

        batch_size = self.settings.search_bulk_batch_size
        for offset in range(checkpoint, len(document_ids), batch_size):
            page_ids = document_ids[offset : offset + batch_size]
            project_page(page_ids, next_offset=offset + len(page_ids))

        self.client.refresh(generation.index_name)
        return len(document_ids)

    def upsert_embedding_job(
        self,
        matter_id: uuid.UUID,
        embedding_job_id: uuid.UUID,
        *,
        operation: SearchProjectionOperation | None = None,
    ) -> int:
        generation = self.ensure(matter_id)
        job = self.db.get(MatterEmbeddingJob, embedding_job_id)
        if job is None or job.matter_id != matter_id:
            raise ValueError("Matter embedding job not found")
        definitions = list(
            self.db.scalars(
                select(MetadataDefinition).where(
                    MetadataDefinition.matter_id == matter_id,
                    MetadataDefinition.status == "ACTIVE",
                )
            )
        )
        checkpoint = 0
        retry_document_ids: list[uuid.UUID] = []
        if operation is not None:
            raw_checkpoint = operation.payload.get("next_document_offset", 0)
            if isinstance(raw_checkpoint, int) and raw_checkpoint >= 0:
                checkpoint = raw_checkpoint
            raw_retry_ids = operation.payload.get("retry_document_ids", [])
            if isinstance(raw_retry_ids, list):
                retry_document_ids = [uuid.UUID(value) for value in raw_retry_ids]

        indexed_count = checkpoint
        document_ids: list[uuid.UUID] = []

        def save_progress(
            *,
            next_offset: int,
            failed_ids: list[str] | None = None,
            skipped_failures: tuple[DocumentProjectionFailure, ...] = (),
        ) -> None:
            if operation is None:
                return
            existing_skips = operation.payload.get("skipped_documents", [])
            skips_by_document = {
                str(value["document_id"]): value
                for value in existing_skips
                if isinstance(value, dict) and value.get("document_id")
            }
            for failure in skipped_failures:
                skips_by_document[failure.document_id] = failure.as_dict()
            operation.payload = {
                **operation.payload,
                "next_document_offset": next_offset,
                "retry_document_ids": failed_ids or [],
                "skipped_documents": list(skips_by_document.values()),
            }
            self.db.commit()

        def flush(*, advances_checkpoint: bool) -> None:
            nonlocal indexed_count
            if not document_ids:
                return
            attempted_ids = list(document_ids)
            documents = list(
                self.db.scalars(
                    select(MatterDocument).where(
                        MatterDocument.matter_id == matter_id,
                        MatterDocument.id.in_(document_ids),
                    )
                )
            )
            next_offset = indexed_count + len(attempted_ids) if advances_checkpoint else indexed_count
            try:
                result = self._bulk_upsert(
                    generation.index_name,
                    documents,
                    definitions,
                    continue_on_projection_error=True,
                )
            except OpenSearchBulkError as exc:
                # OpenSearch applies successful items in a partially failed bulk. Move
                # the source cursor past the attempted page and retain only rejected
                # IDs for the next durable retry.
                failed_ids = exc.failed_document_ids or [str(value) for value in attempted_ids]
                save_progress(next_offset=next_offset, failed_ids=failed_ids)
                raise
            if advances_checkpoint:
                indexed_count = next_offset
            save_progress(
                next_offset=indexed_count,
                skipped_failures=result.failures if result is not None else (),
            )
            document_ids.clear()

        if retry_document_ids:
            document_ids.extend(retry_document_ids)
            flush(advances_checkpoint=False)

        batch_document_ids = self.db.scalars(
            select(MatterEmbeddingBatch.document_ids)
            .where(
                MatterEmbeddingBatch.job_id == job.id,
                MatterEmbeddingBatch.status == "COMPLETED",
            )
            .order_by(MatterEmbeddingBatch.batch_number)
        )
        visited_count = 0
        for batch_ids in batch_document_ids:
            for value in batch_ids:
                if visited_count < checkpoint:
                    visited_count += 1
                    continue
                visited_count += 1
                document_ids.append(uuid.UUID(value))
                if len(document_ids) >= self.settings.search_bulk_batch_size:
                    flush(advances_checkpoint=True)
        flush(advances_checkpoint=True)
        self.client.refresh(generation.index_name)
        generation.document_count = self.client.count(generation.index_name)
        self.db.commit()
        return indexed_count

    def upsert_topic_job(
        self,
        matter_id: uuid.UUID,
        topic_job_id: uuid.UUID,
        *,
        operation: SearchProjectionOperation | None = None,
    ) -> int:
        """Project one topic application's frozen document scope with durable retry checkpoints."""

        generation = self.ensure(matter_id)
        job = self.db.get(MatterTopicJob, topic_job_id)
        if job is None or job.matter_id != matter_id:
            raise ValueError("Matter topic job not found")
        definitions = list(
            self.db.scalars(
                select(MetadataDefinition).where(
                    MetadataDefinition.matter_id == matter_id,
                    MetadataDefinition.status == "ACTIVE",
                )
            )
        )
        checkpoint = 0
        retry_document_ids: list[uuid.UUID] = []
        if operation is not None:
            raw_checkpoint = operation.payload.get("next_document_offset", 0)
            if isinstance(raw_checkpoint, int) and raw_checkpoint >= 0:
                checkpoint = raw_checkpoint
            raw_retry_ids = operation.payload.get("retry_document_ids", [])
            if isinstance(raw_retry_ids, list):
                retry_document_ids = [uuid.UUID(value) for value in raw_retry_ids]

        indexed_count = checkpoint
        document_ids: list[uuid.UUID] = []

        def save_progress(*, next_offset: int, failed_ids: list[str] | None = None) -> None:
            if operation is None:
                return
            operation.payload = {
                **operation.payload,
                "next_document_offset": next_offset,
                "retry_document_ids": failed_ids or [],
            }
            self.db.commit()

        def flush(*, advances_checkpoint: bool) -> None:
            nonlocal indexed_count
            if not document_ids:
                return
            attempted_ids = list(document_ids)
            documents = list(
                self.db.scalars(
                    select(MatterDocument).where(
                        MatterDocument.matter_id == matter_id,
                        MatterDocument.id.in_(attempted_ids),
                    )
                )
            )
            next_offset = indexed_count + len(attempted_ids) if advances_checkpoint else indexed_count
            try:
                self._bulk_upsert(generation.index_name, documents, definitions)
            except OpenSearchBulkError as exc:
                failed_ids = exc.failed_document_ids or [str(value) for value in attempted_ids]
                save_progress(next_offset=next_offset, failed_ids=failed_ids)
                raise
            if advances_checkpoint:
                indexed_count = next_offset
            save_progress(next_offset=indexed_count)
            document_ids.clear()

        if retry_document_ids:
            document_ids.extend(retry_document_ids)
            flush(advances_checkpoint=False)

        batch_document_ids = self.db.scalars(
            select(MatterTopicBatch.document_ids)
            .where(
                MatterTopicBatch.job_id == job.id,
                MatterTopicBatch.status == "COMPLETED",
                MatterTopicBatch.metadata_applied.is_(True),
            )
            .order_by(MatterTopicBatch.batch_number)
        )
        visited_count = 0
        for batch_ids in batch_document_ids:
            for value in batch_ids:
                if visited_count < checkpoint:
                    visited_count += 1
                    continue
                visited_count += 1
                document_ids.append(uuid.UUID(value))
                if len(document_ids) >= self.settings.search_bulk_batch_size:
                    flush(advances_checkpoint=True)
        flush(advances_checkpoint=True)
        self.client.refresh(generation.index_name)
        generation.document_count = self.client.count(generation.index_name)
        self.db.commit()
        return indexed_count

    def delete_documents(self, matter_id: uuid.UUID, document_ids: list[uuid.UUID]) -> int:
        self._lock_matter_search(matter_id)
        generation = self.active(matter_id)
        if generation is None:
            return 0
        self.client.bulk(generation.index_name, (("delete", str(document_id), None) for document_id in document_ids))
        self.client.refresh(generation.index_name)
        generation.document_count = self.client.count(generation.index_name)
        self.db.commit()
        return len(document_ids)

    def _batch_coding_generation(self, matter_id: uuid.UUID) -> SearchIndexGeneration:
        """Use the active index without gating Batch Coding on unrelated schema drift."""

        generation = self.active(matter_id)
        if generation is None:
            return self.ensure(matter_id)
        current_mappings = generation.schema_snapshot.get("mappings")
        current_mappings = current_mappings if isinstance(current_mappings, dict) else {}
        current_properties = current_mappings.get("properties")
        current_properties = current_properties if isinstance(current_properties, dict) else {}
        if "batch_coding" in current_properties:
            return generation

        definitions = list(
            self.db.scalars(
                select(MetadataDefinition)
                .where(MetadataDefinition.matter_id == matter_id, MetadataDefinition.status == "ACTIVE")
                .order_by(MetadataDefinition.key)
            )
        )
        desired = compile_document_index(
            definitions,
            embedding_dimensions=get_embedding_settings().dimensions,
        )
        batch_coding_mapping = desired["mappings"]["properties"]["batch_coding"]
        self.client.update_mapping(
            generation.index_name,
            {"properties": {"batch_coding": batch_coding_mapping}},
        )
        generation.schema_snapshot = {
            **generation.schema_snapshot,
            "mappings": {
                **current_mappings,
                "properties": {
                    **current_properties,
                    "batch_coding": batch_coding_mapping,
                },
            },
        }
        generation.schema_hash = schema_hash(generation.schema_snapshot)
        self.db.commit()
        return generation

    def sync_batch_coding(self, batch_id: uuid.UUID, run_id: uuid.UUID) -> int:
        batch = self.db.get(ReviewBatch, batch_id)
        selection = self.db.get(ReviewBatchSearchCodingRun, batch_id)
        projection = self.db.get(ReviewBatchSearchCodingProjection, (batch_id, run_id))
        if batch is None or projection is None:
            raise ValueError("Batch coding projection not found")
        if not self.settings.search_enabled:
            projection.status = "NOT_CONFIGURED"
            projection.error_message = None
            if selection is not None and selection.review_batch_run_id == run_id:
                selection.status = "NOT_CONFIGURED"
                selection.error_message = None
            self.db.commit()
            return 0

        projection.status = "SYNCING"
        projection.error_message = None
        if selection is not None and selection.review_batch_run_id == run_id:
            selection.status = "SYNCING"
            selection.error_message = None
        self.db.commit()
        try:
            generation = self._batch_coding_generation(batch.matter_id)
            self._lock_matter_search(batch.matter_id)
            document_ids = list(
                self.db.scalars(
                    select(ReviewBatchDocument.matter_document_id)
                    .where(ReviewBatchDocument.review_batch_id == batch.id)
                    .order_by(ReviewBatchDocument.sequence_number)
                )
            )
            for offset in range(0, len(document_ids), self.settings.search_bulk_batch_size):
                page = document_ids[offset : offset + self.settings.search_bulk_batch_size]
                projected_by_document: dict[uuid.UUID, list[dict[str, Any]]] = {document_id: [] for document_id in page}
                rows = self.db.execute(
                    select(ReviewBatchRunValue, MetadataDefinition)
                    .join(
                        MetadataDefinition,
                        MetadataDefinition.id == ReviewBatchRunValue.metadata_definition_id,
                    )
                    .where(
                        ReviewBatchRunValue.review_batch_run_id == run_id,
                        ReviewBatchRunValue.matter_document_id.in_(page),
                        MetadataDefinition.status == "ACTIVE",
                    )
                    .order_by(
                        ReviewBatchRunValue.matter_document_id,
                        ReviewBatchRunValue.metadata_definition_id,
                        ReviewBatchRunValue.value_ordinal,
                    )
                ).all()
                for value, definition in rows:
                    projected = batch_coding_projection_value(
                        value,
                        definition,
                        batch_id=batch.id,
                    )
                    if projected is not None:
                        projected_by_document[value.matter_document_id].append(projected)
                self.client.bulk(
                    generation.index_name,
                    (
                        (
                            "update",
                            str(document_id),
                            {
                                "script": {
                                    "source": (
                                        "if (ctx._source.batch_coding == null) { "
                                        "ctx._source.batch_coding = []; } "
                                        "for (int i = ctx._source.batch_coding.size() - 1; i >= 0; i--) { "
                                        "if (ctx._source.batch_coding[i].batch_id == params.batch_id "
                                        "&& ctx._source.batch_coding[i].run_id == params.run_id) { "
                                        "ctx._source.batch_coding.remove(i); } } "
                                        "ctx._source.batch_coding.addAll(params.values);"
                                    ),
                                    "params": {
                                        "batch_id": str(batch.id),
                                        "run_id": str(run_id),
                                        "values": projected_by_document[document_id],
                                    },
                                }
                            },
                        )
                        for document_id in page
                    ),
                )
            self.client.refresh(generation.index_name)
            projected_at = utcnow()
            self.db.expire(projection)
            projection.status = "READY"
            projection.search_index_generation_id = generation.id
            projection.projected_at = projected_at
            projection.error_message = None
            current_selection = self.db.get(ReviewBatchSearchCodingRun, batch_id)
            if current_selection is not None and current_selection.review_batch_run_id == run_id:
                current_selection.status = "READY"
                current_selection.projected_at = projected_at
                current_selection.error_message = None
            self.db.commit()
            return len(document_ids)
        except Exception as exc:
            self.db.rollback()
            failed_projection = self.db.get(ReviewBatchSearchCodingProjection, (batch_id, run_id))
            if failed_projection is not None:
                failed_projection.status = "FAILED"
                failed_projection.error_message = str(exc)[:4000]
            failed_selection = self.db.get(ReviewBatchSearchCodingRun, batch_id)
            if failed_selection is not None and failed_selection.review_batch_run_id == run_id:
                failed_selection.status = "FAILED"
                failed_selection.error_message = str(exc)[:4000]
            self.db.commit()
            raise

    def _bulk_upsert(
        self,
        index_name: str,
        documents: list[MatterDocument],
        definitions: list[MetadataDefinition],
        *,
        continue_on_projection_error: bool = False,
    ) -> BulkProjectionResult:
        batch_size = self.settings.search_bulk_batch_size
        indexed_count = 0
        all_failures: list[DocumentProjectionFailure] = []
        for offset in range(0, len(documents), batch_size):
            batch = documents[offset : offset + batch_size]
            coding_actors = coded_by_tokens_for_documents(
                self.db,
                [document.id for document in batch],
            )
            fact_states = document_fact_states(self.db, [document.id for document in batch])
            memberships: dict[uuid.UUID, list[uuid.UUID]] = {document.id: [] for document in batch}
            rows = self.db.execute(
                select(ReviewBatchDocument.matter_document_id, ReviewBatchDocument.review_batch_id)
                .join(ReviewBatch, ReviewBatch.id == ReviewBatchDocument.review_batch_id)
                .where(
                    ReviewBatchDocument.matter_document_id.in_(memberships),
                    ReviewBatch.status == "READY",
                )
                .order_by(ReviewBatchDocument.review_batch_id)
            ).all()
            for document_id, review_batch_id in rows:
                memberships[document_id].append(review_batch_id)
            batch_topics: dict[uuid.UUID, list[dict[str, str]]] = {document.id: [] for document in batch}
            topic_rows = self.db.execute(
                select(
                    BatchTopicAssignment.matter_document_id,
                    BatchTopicAssignment.review_batch_id,
                    BatchTopicAssignment.taxonomy_id,
                    BatchTopic.topic_key,
                )
                .join(BatchTopicTaxonomy, BatchTopicTaxonomy.id == BatchTopicAssignment.taxonomy_id)
                .join(BatchTopic, BatchTopic.id == BatchTopicAssignment.topic_id)
                .where(
                    BatchTopicAssignment.matter_document_id.in_(batch_topics),
                    BatchTopicTaxonomy.status == "ACTIVE",
                )
                .order_by(BatchTopicAssignment.review_batch_id, BatchTopic.ordinal)
            ).all()
            for document_id, review_batch_id, taxonomy_id, topic_key in topic_rows:
                batch_topics[document_id].append(
                    {
                        "batch_id": str(review_batch_id),
                        "taxonomy_id": str(taxonomy_id),
                        "topic_key": topic_key,
                    }
                )
            batch_coding: dict[uuid.UUID, list[dict[str, Any]]] = {document.id: [] for document in batch}
            coding_rows = self.db.execute(
                select(
                    ReviewBatchRunValue,
                    MetadataDefinition,
                    ReviewBatchSearchCodingProjection.review_batch_id,
                )
                .join(
                    ReviewBatchSearchCodingProjection,
                    ReviewBatchSearchCodingProjection.review_batch_run_id == ReviewBatchRunValue.review_batch_run_id,
                )
                .join(
                    MetadataDefinition,
                    MetadataDefinition.id == ReviewBatchRunValue.metadata_definition_id,
                )
                .where(
                    ReviewBatchRunValue.matter_document_id.in_(batch_coding),
                    ReviewBatchSearchCodingProjection.status == "READY",
                    MetadataDefinition.status == "ACTIVE",
                )
                .order_by(
                    ReviewBatchSearchCodingProjection.review_batch_id,
                    ReviewBatchSearchCodingProjection.review_batch_run_id,
                    ReviewBatchRunValue.metadata_definition_id,
                    ReviewBatchRunValue.value_ordinal,
                )
            ).all()
            for value, definition, coding_batch_id in coding_rows:
                projected = batch_coding_projection_value(
                    value,
                    definition,
                    batch_id=coding_batch_id,
                )
                if projected is not None:
                    batch_coding[value.matter_document_id].append(projected)
            # All coordinator-session data for this page is now materialized.
            # Release its transaction before worker threads perform artifact I/O
            # and before the OpenSearch bulk request can leave it idle long enough
            # for PostgreSQL's idle-in-transaction timeout to terminate it.
            self.db.commit()
            bind = self.db.get_bind()
            worker_count = min(self.settings.search_projection_document_concurrency, len(batch))
            if bind.dialect.name == "sqlite":
                # The local/test SQLite configuration uses one shared connection,
                # which cannot safely serve multiple sessions at the same time.
                worker_count = 1
            failures: list[DocumentProjectionFailure] = []
            if worker_count <= 1:
                operations = []
                for document in batch:
                    try:
                        projection = build_document_projection(
                            self.db,
                            document,
                            definitions,
                            batch_ids=memberships[document.id],
                            batch_topics=batch_topics[document.id],
                            batch_coding=batch_coding[document.id],
                            coded_by=coding_actors[document.id],
                            fact_state=fact_states[document.id],
                        )
                    except Exception as exc:
                        if not continue_on_projection_error:
                            raise
                        failure = DocumentProjectionFailure(
                            document_id=str(document.id),
                            error_type=type(exc).__name__,
                            error_message=str(exc)[:1000],
                        )
                        failures.append(failure)
                        logger.exception(
                            "Skipping document that failed during full search rebuild document_id=%s",
                            document.id,
                        )
                        continue
                    operations.append(("index", str(document.id), projection))
            else:
                projection_session = sessionmaker(
                    bind=bind,
                    autoflush=False,
                    expire_on_commit=False,
                )

                work_items = [
                    (
                        document.id,
                        memberships[document.id],
                        batch_topics[document.id],
                        batch_coding[document.id],
                        coding_actors[document.id],
                        fact_states[document.id],
                    )
                    for document in batch
                ]

                def build_operation(
                    item: tuple[
                        uuid.UUID,
                        list[uuid.UUID],
                        list[dict[str, str]],
                        list[dict[str, Any]],
                        list[str],
                        str | None,
                    ],
                    session_factory=projection_session,
                ) -> tuple[str, str, dict[str, Any]] | DocumentProjectionFailure:
                    (
                        document_id,
                        document_batch_ids,
                        document_batch_topics,
                        document_batch_coding,
                        document_coding_actors,
                        document_fact_state,
                    ) = item
                    with (
                        worker_database_slot(operation="search-document-projection"),
                        session_factory() as worker_db,
                    ):
                        document = worker_db.get(MatterDocument, document_id)
                        if document is None:
                            error = ValueError("Matter document disappeared during search projection")
                            if not continue_on_projection_error:
                                raise error
                            return DocumentProjectionFailure(
                                document_id=str(document_id),
                                error_type=type(error).__name__,
                                error_message=str(error),
                            )
                        try:
                            projection = build_document_projection(
                                worker_db,
                                document,
                                definitions,
                                batch_ids=document_batch_ids,
                                batch_topics=document_batch_topics,
                                batch_coding=document_batch_coding,
                                coded_by=document_coding_actors,
                                fact_state=document_fact_state,
                            )
                        except Exception as exc:
                            if not continue_on_projection_error:
                                raise
                            logger.exception(
                                "Skipping document that failed during full search rebuild document_id=%s",
                                document_id,
                            )
                            return DocumentProjectionFailure(
                                document_id=str(document_id),
                                error_type=type(exc).__name__,
                                error_message=str(exc)[:1000],
                            )
                        return "index", str(document_id), projection

                with ThreadPoolExecutor(
                    max_workers=worker_count,
                    thread_name_prefix="search-projection",
                ) as executor:
                    results = list(executor.map(build_operation, work_items))
                failures.extend(result for result in results if isinstance(result, DocumentProjectionFailure))
                operations = [result for result in results if not isinstance(result, DocumentProjectionFailure)]
            if operations:
                try:
                    self.client.bulk(index_name, operations)
                except OpenSearchBulkError as exc:
                    if not continue_on_projection_error or exc.retryable:
                        raise
                    failed_document_ids = set(exc.failed_document_ids)
                    failures.extend(
                        DocumentProjectionFailure(
                            document_id=document_id,
                            error_type="OpenSearchPayloadTooLarge",
                            error_message=(
                                "Document was skipped during search projection because its individual "
                                "OpenSearch payload exceeded the request-size limit"
                            ),
                        )
                        for document_id in exc.failed_document_ids
                    )
                    operations = [operation for operation in operations if operation[1] not in failed_document_ids]
            indexed_count += len(operations)
            all_failures.extend(failures)
        return BulkProjectionResult(indexed_count=indexed_count, failures=tuple(all_failures))


def sync_review_batch_search(batch_id: uuid.UUID, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    with SessionLocal() as db:
        batch = db.get(ReviewBatch, batch_id)
        if batch is None:
            raise ValueError("Review batch not found")
        if batch.status != "READY":
            raise ValueError("Review batch membership is not ready")
        if not settings.search_enabled:
            batch.search_status = "NOT_CONFIGURED"
            batch.search_error_message = None
            db.commit()
            return
        batch.search_status = "SYNCING"
        batch.search_error_message = None
        db.commit()
        client = OpenSearchClient(settings)
        try:
            manager = SearchIndexManager(db, client, settings)
            generation = manager.ensure(batch.matter_id)
            manager._lock_matter_search(batch.matter_id)
            document_ids = list(
                db.scalars(
                    select(ReviewBatchDocument.matter_document_id)
                    .where(ReviewBatchDocument.review_batch_id == batch.id)
                    .order_by(ReviewBatchDocument.sequence_number)
                )
            )
            active_taxonomy = db.scalar(
                select(BatchTopicTaxonomy).where(
                    BatchTopicTaxonomy.review_batch_id == batch.id,
                    BatchTopicTaxonomy.status == "ACTIVE",
                )
            )
            topics_by_document: dict[uuid.UUID, list[dict[str, str]]] = {
                document_id: [] for document_id in document_ids
            }
            if active_taxonomy is not None:
                rows = db.execute(
                    select(BatchTopicAssignment.matter_document_id, BatchTopic.topic_key)
                    .join(BatchTopic, BatchTopic.id == BatchTopicAssignment.topic_id)
                    .where(BatchTopicAssignment.taxonomy_id == active_taxonomy.id)
                    .order_by(BatchTopic.ordinal)
                ).all()
                for document_id, topic_key in rows:
                    topics_by_document[document_id].append(
                        {
                            "batch_id": str(batch.id),
                            "taxonomy_id": str(active_taxonomy.id),
                            "topic_key": topic_key,
                        }
                    )
            for offset in range(0, len(document_ids), settings.search_bulk_batch_size):
                page = document_ids[offset : offset + settings.search_bulk_batch_size]
                # Keep the transaction holding the matter search lock alive
                # while bulk pages are written to the external search service.
                # Otherwise a large batch can finish indexing but lose its DB
                # connection before persisting the final READY status.
                db.execute(select(1))
                client.bulk(
                    generation.index_name,
                    (
                        (
                            "update",
                            str(document_id),
                            {
                                "script": {
                                    "source": (
                                        "if (ctx._source.batch_ids == null) { ctx._source.batch_ids = []; } "
                                        "if (!ctx._source.batch_ids.contains(params.batch_id)) { "
                                        "ctx._source.batch_ids.add(params.batch_id); } "
                                        "if (ctx._source.batch_topics == null) { ctx._source.batch_topics = []; } "
                                        "for (int i = ctx._source.batch_topics.size() - 1; i >= 0; i--) { "
                                        "if (ctx._source.batch_topics[i].batch_id == params.batch_id) { "
                                        "ctx._source.batch_topics.remove(i); } } "
                                        "ctx._source.batch_topics.addAll(params.topics);"
                                    ),
                                    "params": {
                                        "batch_id": str(batch.id),
                                        "topics": topics_by_document[document_id],
                                    },
                                }
                            },
                        )
                        for document_id in page
                    ),
                )
            db.execute(select(1))
            client.refresh(generation.index_name)
            batch.search_status = "READY"
            batch.search_error_message = None
            db.commit()
            logger.info(
                "Completed review batch search projection batch_id=%s matter_id=%s documents=%s",
                batch.id,
                batch.matter_id,
                len(document_ids),
            )
        except Exception as exc:
            db.rollback()
            failed = db.get(ReviewBatch, batch_id)
            if failed is not None:
                failed.search_status = "FAILED"
                failed.search_error_message = str(exc)[:4000]
                db.commit()
            logger.exception("Review batch search projection failed batch_id=%s", batch_id)
            raise
        finally:
            client.close()


def process_search_operation(operation_id: uuid.UUID) -> None:
    with SessionLocal() as db:
        operation = db.get(SearchProjectionOperation, operation_id)
        if operation is None:
            raise ValueError("Search projection operation not found")
        if operation.status == "COMPLETED":
            return
        operation.status = "RUNNING"
        operation.started_at = operation.started_at or utcnow()
        operation.attempt_count += 1
        db.commit()
        logger.info(
            "Starting search projection operation_id=%s kind=%s matter_id=%s",
            operation.id,
            operation.kind,
            operation.matter_id,
        )
        settings = get_settings()
        client = OpenSearchClient(settings)
        try:
            manager = SearchIndexManager(db, client, settings)
            if operation.kind in {"SCHEMA_SYNC", "REBUILD"}:
                generation = manager.ensure(
                    operation.matter_id,
                    force=operation.kind == "REBUILD",
                    operation=operation if operation.kind == "REBUILD" else None,
                )
                requested_backfill = operation.payload.get("metadata_backfill_fields")
                if operation.kind == "SCHEMA_SYNC" and isinstance(requested_backfill, list):
                    matter = db.get(Matter, operation.matter_id)
                    if matter is None:
                        raise ValueError("Matter not found")
                    definitions = list(
                        db.scalars(
                            select(MetadataDefinition).where(
                                MetadataDefinition.matter_id == matter.id,
                                MetadataDefinition.status == "ACTIVE",
                            )
                        )
                    )
                    manager.backfill_requested_metadata_fields(
                        generation.index_name,
                        matter,
                        definitions,
                        tuple(str(value) for value in requested_backfill),
                        operation=operation,
                    )
            elif operation.kind == "DOCUMENT_UPSERT":
                topic_job_id = operation.payload.get("topic_job_id")
                embedding_job_id = operation.payload.get("embedding_job_id")
                if topic_job_id:
                    manager.upsert_topic_job(
                        operation.matter_id,
                        uuid.UUID(topic_job_id),
                        operation=operation,
                    )
                elif embedding_job_id:
                    manager.upsert_embedding_job(
                        operation.matter_id,
                        uuid.UUID(embedding_job_id),
                        operation=operation,
                    )
                else:
                    document_ids = [uuid.UUID(value) for value in operation.payload.get("document_ids", [])]
                    raw_definition_ids = operation.payload.get("metadata_definition_ids")
                    if isinstance(raw_definition_ids, list) and raw_definition_ids:
                        manager.upsert_metadata_fields(
                            operation.matter_id,
                            document_ids,
                            [uuid.UUID(value) for value in raw_definition_ids],
                            operation=operation,
                        )
                    else:
                        manager.upsert_documents(
                            operation.matter_id,
                            document_ids,
                            operation=operation,
                        )
            elif operation.kind == "DOCUMENT_DELETE":
                manager.delete_documents(
                    operation.matter_id,
                    [uuid.UUID(value) for value in operation.payload.get("document_ids", [])],
                )
            elif operation.kind == "BATCH_CODING_SYNC":
                manager.sync_batch_coding(
                    uuid.UUID(operation.payload["batch_id"]),
                    uuid.UUID(operation.payload["run_id"]),
                )
            else:
                raise ValueError(f"Unsupported search projection operation: {operation.kind}")
            operation.status = "COMPLETED"
            operation.completed_at = utcnow()
            operation.error_message = None
            db.commit()
            logger.info(
                "Completed search projection operation_id=%s kind=%s matter_id=%s",
                operation.id,
                operation.kind,
                operation.matter_id,
            )
        except SearchReindexRequired as exc:
            db.rollback()
            operation = db.get(SearchProjectionOperation, operation_id)
            if operation is None:
                raise ValueError("Search projection operation disappeared while recording its result") from exc
            operation.status = "AWAITING_USER"
            operation.payload = {**operation.payload, "schema_change": exc.plan.as_dict()}
            operation.error_message = None
            db.commit()
            logger.info(
                "Search projection requires confirmation operation_id=%s matter_id=%s reasons=%s",
                operation.id,
                operation.matter_id,
                list(exc.plan.reasons),
            )
        except Exception as exc:
            db.rollback()
            operation = db.get(SearchProjectionOperation, operation_id)
            if operation is None:
                raise ValueError("Search projection operation disappeared while recording its failure") from exc
            operation.status = "FAILED"
            operation.error_message = str(exc)[:4000]
            db.commit()
            logger.exception(
                "Search projection failed operation_id=%s kind=%s matter_id=%s",
                operation.id,
                operation.kind,
                operation.matter_id,
            )
            raise
        finally:
            client.close()
