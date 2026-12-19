import re
from datetime import date, datetime, timezone
from typing import Any

from fastapi import HTTPException, status

from app.metadata_hierarchy import (
    HIERARCHY_ROOT,
    enum_option_map,
    hierarchy_path_label,
    hierarchy_path_parent,
    is_hierarchical_field,
    parse_hierarchy_path,
)
from app.models import MetadataDefinition
from app.schemas import (
    DateHistogramInterval,
    MatterDateHistogramResponse,
    MatterFacetValuesResponse,
    MatterSearchFilter,
    MatterSearchRequest,
    MatterSearchResponse,
)
from app.search.client import OpenSearchClient
from app.search.mappings import CODED_BY_FIELD, metadata_query_path

DEFAULT_QUERY_FIELDS = [
    "original_filename^2",
    "email_subject^2",
    "email_from",
    "email_to",
    "email_cc",
    "email_bcc",
    "custodian_names",
    "source_path",
    "body_text",
]
RRF_SEARCH_PIPELINE = "pvr-hybrid-rrf-v1"
SEMANTIC_CANDIDATE_FLOOR = 100
DEFAULT_FACET_SIZE = 8


def _definition_map(definitions: list[MetadataDefinition]) -> dict[str, MetadataDefinition]:
    return {
        definition.key: definition
        for definition in definitions
        if definition.status == "ACTIVE" and definition.searchable
    }


def _bad_request(message: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=message)


def _typed_value(definition: MetadataDefinition, value: Any) -> Any:
    try:
        if definition.type in {"TEXT", "LONG_TEXT", "ENUM"}:
            if not isinstance(value, str):
                raise TypeError
            if definition.type == "ENUM":
                allowed = {item["key"] for item in definition.allowed_values or [] if item.get("active", True)}
                if value not in allowed:
                    raise _bad_request(f"Value '{value}' is not active for field '{definition.key}'")
            if definition.type == "TEXT" and definition.hierarchy_separator is not None:
                value = definition.hierarchy_separator.join(
                    parse_hierarchy_path(value, definition.hierarchy_separator)
                )
            return value.lower() if definition.normalize_to_lowercase else value
        if definition.type == "INTEGER":
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError
            return value
        if definition.type == "DECIMAL":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError
            return value
        if definition.type == "BOOLEAN":
            if not isinstance(value, bool):
                raise TypeError
            return value
        if definition.type == "DATE":
            if isinstance(value, datetime):
                raise TypeError
            return value.isoformat() if isinstance(value, date) else date.fromisoformat(value).isoformat()
        if definition.type == "DATETIME":
            if isinstance(value, datetime):
                return value.isoformat()
            return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    except (AttributeError, TypeError, ValueError) as exc:
        raise _bad_request(f"Invalid {definition.type} value for field '{definition.key}'") from exc
    raise _bad_request(f"Field '{definition.key}' does not support search values")


def _filter_clause(search_filter: MatterSearchFilter, definition: MetadataDefinition) -> dict[str, Any]:
    field_type = definition.type
    if field_type == "JSON":
        raise _bad_request(f"Field '{definition.key}' does not support search filters")
    exact_path = metadata_query_path(definition, exact=definition.facetable)
    if search_filter.operator == "EXISTS":
        return {"exists": {"field": metadata_query_path(definition)}}
    if search_filter.operator == "NOT_EXISTS":
        return {"bool": {"must_not": [{"exists": {"field": metadata_query_path(definition)}}]}}
    if search_filter.operator == "EQ":
        value = _typed_value(definition, search_filter.value)
        if is_hierarchical_field(definition):
            return _hierarchy_filter(definition.key, [value])
        if field_type in {"TEXT", "LONG_TEXT"} and not definition.facetable:
            return {"match_phrase": {metadata_query_path(definition): value}}
        return {"term": {exact_path: value}}
    if search_filter.operator == "IN":
        if field_type in {"TEXT", "LONG_TEXT"} and not definition.facetable:
            raise _bad_request(f"Field '{definition.key}' must be facetable to use IN")
        clauses: list[dict[str, Any]] = []
        if search_filter.values:
            values = [_typed_value(definition, value) for value in search_filter.values]
            clauses.append(
                _hierarchy_filter(definition.key, values)
                if is_hierarchical_field(definition)
                else {"terms": {exact_path: values}}
            )
        if search_filter.include_missing:
            clauses.append({"bool": {"must_not": [{"exists": {"field": metadata_query_path(definition)}}]}})
        if len(clauses) == 1:
            return clauses[0]
        return {"bool": {"should": clauses, "minimum_should_match": 1}}
    if search_filter.operator == "NOT_IN":
        if field_type in {"TEXT", "LONG_TEXT"} and not definition.facetable:
            raise _bad_request(f"Field '{definition.key}' must be facetable to use NOT_IN")
        values = [_typed_value(definition, value) for value in search_filter.values or []]
        excluded = (
            _hierarchy_filter(definition.key, values)
            if is_hierarchical_field(definition)
            else {"terms": {exact_path: values}}
        )
        return {"bool": {"must_not": [excluded]}}
    if search_filter.operator == "RANGE":
        if field_type not in {"INTEGER", "DECIMAL", "DATE", "DATETIME"}:
            raise _bad_request(f"Field '{definition.key}' does not support RANGE")
        bounds = {}
        if search_filter.from_value is not None:
            bounds["gte"] = _typed_value(definition, search_filter.from_value)
        if search_filter.to_value is not None:
            bounds["lte"] = _typed_value(definition, search_filter.to_value)
        return {"range": {metadata_query_path(definition): bounds}}
    raise _bad_request(f"Unsupported filter operator: {search_filter.operator}")


def _coded_by_filter_clause(search_filter: MatterSearchFilter) -> dict[str, Any]:
    """Compile the built-in coding-provenance filter.

    Coded-by values are opaque actor tokens projected from the metadata-event
    ledger.  They intentionally support the same selection, negation, and
    presence operations as a normal flat facet, but are not user-configurable
    metadata.
    """

    if search_filter.operator == "EXISTS":
        return {"exists": {"field": CODED_BY_FIELD}}
    if search_filter.operator == "NOT_EXISTS":
        return {"bool": {"must_not": [{"exists": {"field": CODED_BY_FIELD}}]}}
    if search_filter.operator == "EQ" and isinstance(search_filter.value, str):
        return {"term": {CODED_BY_FIELD: search_filter.value}}
    if search_filter.operator in {"IN", "NOT_IN"}:
        values = search_filter.values or []
        if not all(isinstance(value, str) for value in values):
            raise _bad_request("Coded by filters accept actor keys only")
        clause: dict[str, Any] = {"terms": {CODED_BY_FIELD: values}}
        if search_filter.operator == "NOT_IN":
            return {"bool": {"must_not": [clause]}}
        clauses = [clause] if values else []
        if search_filter.include_missing:
            clauses.append({"bool": {"must_not": [{"exists": {"field": CODED_BY_FIELD}}]}})
        if len(clauses) == 1:
            return clauses[0]
        return {"bool": {"should": clauses, "minimum_should_match": 1}}
    raise _bad_request(f"Coded by does not support {search_filter.operator}")


def _hierarchy_filter(field: str, values: list[Any]) -> dict[str, Any]:
    return {
        "nested": {
            "path": "hierarchy_facets",
            "query": {
                "bool": {
                    "filter": [
                        {"term": {"hierarchy_facets.field": field}},
                        {"terms": {"hierarchy_facets.node_id": values}},
                    ]
                }
            },
        }
    }


def _hierarchy_aggregation(field: str, *, parent: str | None, size: int) -> dict[str, Any]:
    return {
        "nested": {"path": "hierarchy_facets"},
        "aggs": {
            "scope": {
                "filter": {
                    "bool": {
                        "filter": [
                            {"term": {"hierarchy_facets.field": field}},
                            {"term": {"hierarchy_facets.parent_id": parent or HIERARCHY_ROOT}},
                        ]
                    }
                },
                "aggs": {
                    "values": {
                        "terms": {"field": "hierarchy_facets.node_id", "size": size},
                        "aggs": {
                            "documents": {"reverse_nested": {}},
                            "children": {"filter": {"term": {"hierarchy_facets.has_children": True}}},
                        },
                    }
                },
            }
        },
    }


def _keyword_query(filters: list[dict[str, Any]], query: str, query_fields: list[str]) -> dict[str, Any]:
    return {
        "bool": {
            "filter": filters,
            "must": [
                {
                    "simple_query_string": {
                        "query": query,
                        "fields": query_fields,
                        "default_operator": "and",
                        "analyze_wildcard": True,
                    }
                }
            ],
        }
    }


def _semantic_query(
    filters: list[dict[str, Any]],
    query_vector: list[float],
    *,
    candidate_count: int,
    minimum_similarity: float | None = None,
) -> dict[str, Any]:
    vector_query: dict[str, Any] = {
        "vector": query_vector,
        "filter": {"bool": {"filter": filters}},
    }
    if minimum_similarity is None:
        vector_query["k"] = candidate_count
    else:
        vector_query["min_score"] = cosine_similarity_to_opensearch_score(minimum_similarity)
    return {
        "nested": {
            "path": "chunks",
            "query": {
                "knn": {
                    "chunks.embedding": vector_query
                }
            },
            "score_mode": "max",
            "inner_hits": {
                "size": 1,
                "_source": {
                    "includes": [
                        "chunks.chunk_id",
                        "chunks.ordinal",
                        "chunks.char_start",
                        "chunks.char_end",
                        "chunks.text",
                    ]
                },
            },
        }
    }


def cosine_similarity_to_opensearch_score(similarity: float) -> float:
    """Convert cosine similarity to the OpenSearch 3 cosinesimil relevance score."""

    return (1.0 + similarity) / 2.0


def compile_search_request(
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    tenant_id: str,
    matter_id: str,
    query_vector: list[float] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    catalog = _definition_map(definitions)
    filters: list[dict[str, Any]] = [
        {"term": {"tenant_id": tenant_id}},
        {"term": {"matter_id": matter_id}},
        *(required_filters or []),
    ]
    for search_filter in request.filters:
        if search_filter.field == CODED_BY_FIELD:
            filters.append(_coded_by_filter_clause(search_filter))
            continue
        definition = catalog.get(search_filter.field)
        if definition is None:
            raise _bad_request(f"Unknown or non-searchable field: {search_filter.field}")
        filters.append(_filter_clause(search_filter, definition))

    if request.query_fields:
        query_fields = []
        for key in request.query_fields:
            definition = catalog.get(key)
            if definition is None or definition.type not in {"TEXT", "LONG_TEXT"}:
                raise _bad_request(f"Field '{key}' is not a searchable text field")
            query_fields.append(metadata_query_path(definition))
    else:
        query_fields = [
            *DEFAULT_QUERY_FIELDS,
            *[
                metadata_query_path(definition)
                for definition in catalog.values()
                if definition.type in {"TEXT", "LONG_TEXT"}
            ],
        ]

    if request.search_mode != "KEYWORD" and query_vector is None:
        raise _bad_request(f"{request.search_mode} search requires a query vector")

    if not request.query:
        query: dict[str, Any] = {"bool": {"filter": filters}}
    elif request.search_mode == "KEYWORD":
        query = _keyword_query(filters, request.query, query_fields)
    else:
        candidate_count = request.candidate_limit or min(
            10_000, max(SEMANTIC_CANDIDATE_FLOOR, request.offset + request.size)
        )
        semantic_query = _semantic_query(
            filters,
            query_vector or [],
            candidate_count=candidate_count,
            minimum_similarity=request.minimum_similarity,
        )
        if request.search_mode == "SEMANTIC":
            query = semantic_query
        else:
            query = {
                "hybrid": {
                    "pagination_depth": candidate_count,
                    "queries": [
                        _keyword_query(filters, request.query, query_fields),
                        semantic_query,
                    ]
                }
            }

    aggregations: dict[str, Any] = {}
    for key in request.facets:
        if key == CODED_BY_FIELD:
            aggregations[key] = {"terms": {"field": CODED_BY_FIELD, "size": DEFAULT_FACET_SIZE}}
            continue
        definition = catalog.get(key)
        if definition is None or not definition.facetable:
            raise _bad_request(f"Unknown or non-facetable field: {key}")
        if is_hierarchical_field(definition):
            aggregations[key] = _hierarchy_aggregation(key, parent=None, size=DEFAULT_FACET_SIZE)
        else:
            aggregations[key] = {
                "terms": {"field": metadata_query_path(definition, exact=True), "size": DEFAULT_FACET_SIZE}
            }

    sort: list[dict[str, Any]] = []
    for item in request.sort:
        if item.field in {"_score", "created_at"}:
            path = item.field
        else:
            definition = catalog.get(item.field)
            if definition is None or definition.type in {"LONG_TEXT", "JSON"}:
                raise _bad_request(f"Field '{item.field}' is not sortable")
            if definition.type == "TEXT" and not definition.facetable:
                raise _bad_request(f"Text field '{item.field}' must be facetable to sort")
            path = metadata_query_path(definition, exact=definition.type == "TEXT")
        if path == "_score":
            sort.append({path: item.direction.lower()})
        else:
            sort.append({path: {"order": item.direction.lower(), "missing": "_last"}})

    body: dict[str, Any] = {
        "from": request.offset,
        "size": request.size,
        "track_total_hits": True,
        "_source": {"excludes": ["chunks.embedding"]},
        "query": query,
    }
    if request.query and request.search_mode != "SEMANTIC":
        body["highlight"] = {
            "pre_tags": ["<mark>"],
            "post_tags": ["</mark>"],
            "fragment_size": 180,
            "number_of_fragments": 2,
            "fields": {field.split("^")[0]: {} for field in query_fields},
        }
    if aggregations:
        body["aggs"] = aggregations
    if sort:
        body["sort"] = sort
    return body


def compile_keyword_search_scope(
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    tenant_id: str,
    matter_id: str,
) -> dict[str, Any]:
    """Compile a frozen keyword result set into a filter usable by a later semantic search."""
    if request.search_mode != "KEYWORD":
        raise ValueError("Only keyword search scopes can be compiled as a document filter")
    scoped = request.model_copy(update={"facets": [], "sort": [], "offset": 0, "size": 1})
    return compile_search_request(
        scoped,
        definitions,
        tenant_id=tenant_id,
        matter_id=matter_id,
    )["query"]


def compile_search_export_request(
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    tenant_id: str,
    matter_id: str,
    source_paths: list[str],
    page_size: int,
    query_vector: list[float] | None = None,
    search_after: list[Any] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compile the current search for deterministic PIT/search_after export."""

    scoped = request.model_copy(update={"offset": 0, "size": min(page_size, 500), "facets": []})
    body = compile_search_request(
        scoped,
        definitions,
        tenant_id=tenant_id,
        matter_id=matter_id,
        query_vector=query_vector,
        required_filters=required_filters,
    )
    body.pop("from", None)
    body.pop("aggs", None)
    body.pop("highlight", None)
    body["size"] = page_size
    body["track_total_hits"] = search_after is None
    body["_source"] = {"includes": sorted({"document_id", *source_paths})}

    sort = list(body.get("sort") or [])
    if not sort:
        sort = ([{"_score": "desc"}] if request.query else [])
    if not any("document_id" in item for item in sort):
        sort.append({"document_id": "asc"})
    body["sort"] = sort
    if search_after is not None:
        body["search_after"] = search_after
    return body


def compile_facet_values_request(
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    field: str,
    tenant_id: str,
    matter_id: str,
    value_query: str | None,
    size: int,
    parent: str | None = None,
    include_values: list[str] | None = None,
    query_vector: list[float] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    catalog = _definition_map(definitions)
    definition = catalog.get(field)
    built_in = field == CODED_BY_FIELD
    if not built_in and (definition is None or not definition.facetable):
        raise _bad_request(f"Unknown or non-facetable field: {field}")
    scoped = request.model_copy(
        update={
            "filters": [item for item in request.filters if item.field != field],
            "facets": [field],
            "offset": 0,
            "size": 1,
        }
    )
    body = compile_search_request(
        scoped,
        definitions,
        tenant_id=tenant_id,
        matter_id=matter_id,
        query_vector=query_vector,
        required_filters=required_filters,
    )
    body["size"] = 0
    body.pop("highlight", None)
    facet_path = CODED_BY_FIELD if built_in else metadata_query_path(definition, exact=True)
    body["aggs"][f"{field}__missing"] = {"missing": {"field": facet_path}}
    if built_in:
        if parent is not None:
            raise _bad_request(f"Field '{field}' is not hierarchical")
        terms = body["aggs"][field]["terms"]
        terms["size"] = size
        if include_values is not None:
            terms["include"] = include_values
        elif value_query:
            terms["include"] = f".*{re.escape(value_query)}.*"
        return body
    if is_hierarchical_field(definition):
        if definition.type == "ENUM":
            options = enum_option_map(definition)
            if parent is not None and parent not in options:
                raise _bad_request(f"Unknown parent value '{parent}' for field '{field}'")
        elif parent is not None and definition.hierarchy_separator is not None:
            try:
                parent = definition.hierarchy_separator.join(
                    parse_hierarchy_path(parent, definition.hierarchy_separator)
                )
            except ValueError as exc:
                raise _bad_request(f"Invalid parent value for field '{field}'") from exc
        body["aggs"][field] = _hierarchy_aggregation(field, parent=parent, size=size)
        terms = body["aggs"][field]["aggs"]["scope"]["aggs"]["values"]["terms"]
        if include_values is not None:
            terms["include"] = include_values
        elif value_query:
            normalized_query = value_query.lower() if definition.normalize_to_lowercase else value_query
            terms["include"] = f".*{re.escape(normalized_query)}.*"
        return body
    if parent is not None:
        raise _bad_request(f"Field '{field}' is not hierarchical")
    terms = body["aggs"][field]["terms"]
    terms["size"] = size
    if include_values is not None:
        terms["include"] = [
            value.lower() if definition.normalize_to_lowercase else value
            for value in include_values
        ]
    elif value_query:
        normalized_query = value_query.lower() if definition.normalize_to_lowercase else value_query
        terms["include"] = f".*{re.escape(normalized_query)}.*"
    return body


def batch_topic_filter(*, batch_id: str, taxonomy_id: str, topic_keys: list[str]) -> dict[str, Any]:
    return {
        "nested": {
            "path": "batch_topics",
            "query": {
                "bool": {
                    "filter": [
                        {"term": {"batch_topics.batch_id": batch_id}},
                        {"term": {"batch_topics.taxonomy_id": taxonomy_id}},
                        {"terms": {"batch_topics.topic_key": topic_keys}},
                    ]
                }
            },
        }
    }


def batch_coding_value_path(definition: MetadataDefinition, *, exact: bool = True) -> str:
    if definition.type in {"TEXT", "LONG_TEXT"}:
        return "batch_coding.value_text.exact" if exact else "batch_coding.value_text"
    if definition.type == "ENUM":
        return "batch_coding.value_keyword"
    if definition.type == "INTEGER":
        return "batch_coding.value_long"
    if definition.type == "DECIMAL":
        return "batch_coding.value_double"
    if definition.type == "BOOLEAN":
        return "batch_coding.value_boolean"
    if definition.type == "DATE":
        return "batch_coding.value_date"
    if definition.type == "DATETIME":
        return "batch_coding.value_datetime"
    raise _bad_request(f"Field '{definition.key}' does not support batch coding search")


def batch_coding_filter(
    *,
    batch_id: str,
    run_id: str,
    definition: MetadataDefinition,
    values: list[Any],
    minimum_confidence: float | None = None,
    maximum_confidence: float | None = None,
) -> dict[str, Any]:
    filters: list[dict[str, Any]] = [
        {"term": {"batch_coding.batch_id": batch_id}},
        {"term": {"batch_coding.run_id": run_id}},
        {"term": {"batch_coding.field_id": str(definition.id)}},
        {
            "terms": {
                batch_coding_value_path(definition): [
                    _typed_value(definition, value) for value in values
                ]
            }
        },
    ]
    confidence_range: dict[str, float] = {}
    if minimum_confidence is not None:
        confidence_range["gte"] = minimum_confidence
    if maximum_confidence is not None:
        confidence_range["lt"] = maximum_confidence
    if confidence_range:
        filters.append({"range": {"batch_coding.confidence": confidence_range}})
    return {
        "nested": {
            "path": "batch_coding",
            "query": {"bool": {"filter": filters}},
        }
    }


def compile_batch_coding_facet_request(
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    definition: MetadataDefinition,
    tenant_id: str,
    matter_id: str,
    batch_id: str,
    run_id: str,
    minimum_confidence: float | None = None,
    maximum_confidence: float | None = None,
    query_vector: list[float] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body = compile_search_request(
        request.model_copy(update={"facets": [], "offset": 0, "size": 1}),
        definitions,
        tenant_id=tenant_id,
        matter_id=matter_id,
        query_vector=query_vector,
        required_filters=required_filters,
    )
    body["size"] = 0
    body.pop("highlight", None)
    scope_filters: list[dict[str, Any]] = [
        {"term": {"batch_coding.batch_id": batch_id}},
        {"term": {"batch_coding.run_id": run_id}},
        {"term": {"batch_coding.field_id": str(definition.id)}},
    ]
    confidence_range: dict[str, float] = {}
    if minimum_confidence is not None:
        confidence_range["gte"] = minimum_confidence
    if maximum_confidence is not None:
        confidence_range["lt"] = maximum_confidence
    if confidence_range:
        scope_filters.append({"range": {"batch_coding.confidence": confidence_range}})
    body["aggs"] = {
        "batch_coding": {
            "nested": {"path": "batch_coding"},
            "aggs": {
                "scope": {
                    "filter": {
                        "bool": {
                            "filter": scope_filters
                        }
                    },
                    "aggs": {
                        "values": {
                            "terms": {
                                "field": batch_coding_value_path(definition),
                                "size": 200,
                            }
                        }
                    },
                }
            },
        }
    }
    return body


def compile_batch_topic_facet_request(
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    tenant_id: str,
    matter_id: str,
    batch_id: str,
    taxonomy_id: str,
    query_vector: list[float] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body = compile_search_request(
        request.model_copy(update={"facets": [], "offset": 0, "size": 1}),
        definitions,
        tenant_id=tenant_id,
        matter_id=matter_id,
        query_vector=query_vector,
        required_filters=required_filters,
    )
    body["size"] = 0
    body.pop("highlight", None)
    body["aggs"] = {
        "batch_topics": {
            "nested": {"path": "batch_topics"},
            "aggs": {
                "scope": {
                    "filter": {
                        "bool": {
                            "filter": [
                                {"term": {"batch_topics.batch_id": batch_id}},
                                {"term": {"batch_topics.taxonomy_id": taxonomy_id}},
                            ]
                        }
                    },
                    "aggs": {"values": {"terms": {"field": "batch_topics.topic_key", "size": 200}}},
                }
            },
        }
    }
    return body


def compile_date_histogram_request(
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    field: str,
    interval: DateHistogramInterval,
    tenant_id: str,
    matter_id: str,
    query_vector: list[float] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    definition = _definition_map(definitions).get(field)
    if definition is None or definition.type not in {"DATE", "DATETIME"}:
        raise _bad_request(f"Unknown or non-date field: {field}")
    scoped = request.model_copy(
        update={
            "filters": [item for item in request.filters if item.field != field],
            "facets": [],
            "offset": 0,
            "size": 1,
        }
    )
    body = compile_search_request(
        scoped,
        definitions,
        tenant_id=tenant_id,
        matter_id=matter_id,
        query_vector=query_vector,
        required_filters=required_filters,
    )
    body["size"] = 0
    body.pop("highlight", None)
    body["aggs"] = {
        field: {
            "date_histogram": {
                "field": metadata_query_path(definition),
                "calendar_interval": interval,
                "time_zone": "UTC",
                "min_doc_count": 0,
            }
        }
    }
    return body


def _best_passage(hit: dict[str, Any]) -> dict[str, Any] | None:
    nested_hits = hit.get("inner_hits", {}).get("chunks", {}).get("hits", {}).get("hits", [])
    if not nested_hits:
        return None
    nested_hit = nested_hits[0]
    source = nested_hit.get("_source") or {}
    if isinstance(source.get("chunks"), dict):
        source = source["chunks"]
    required = {"chunk_id", "ordinal", "char_start", "char_end", "text"}
    if not required.issubset(source):
        return None
    return {
        "chunk_id": source["chunk_id"],
        "ordinal": source["ordinal"],
        "char_start": source["char_start"],
        "char_end": source["char_end"],
        "text": source["text"],
        "score": nested_hit.get("_score"),
    }


def _hit_highlights(hit: dict[str, Any]) -> dict[str, list[str]]:
    highlights = hit.get("highlight") or {}
    if not isinstance(highlights, dict):
        return {}
    normalized: dict[str, list[str]] = {}
    for field, fragments in highlights.items():
        if isinstance(fragments, str):
            fragments = [fragments]
        if not isinstance(fragments, list):
            continue
        values = [fragment for fragment in fragments if isinstance(fragment, str)]
        if values:
            normalized[str(field)] = values
    return normalized


def _facet_bucket_value(definition: MetadataDefinition | None, bucket: dict[str, Any]) -> Any:
    if definition is not None and definition.type == "BOOLEAN":
        key_as_string = bucket.get("key_as_string")
        if isinstance(key_as_string, str):
            return key_as_string.casefold() == "true"
        return bucket.get("key") in {True, "1", "true"}
    return bucket["key"]


def _facet_buckets(definition: MetadataDefinition | None, aggregation: dict[str, Any]) -> list[dict[str, Any]]:
    if definition is not None and is_hierarchical_field(definition):
        return aggregation.get("scope", {}).get("values", {}).get("buckets", [])
    return aggregation.get("buckets", [])


def _facet_has_more(definition: MetadataDefinition | None, aggregation: dict[str, Any]) -> bool:
    if definition is not None and is_hierarchical_field(definition):
        aggregation = aggregation.get("scope", {}).get("values", {})
    return int(aggregation.get("sum_other_doc_count", 0)) > 0


def _facet_value(definition: MetadataDefinition | None, bucket: dict[str, Any]) -> dict[str, Any]:
    value = _facet_bucket_value(definition, bucket)
    result: dict[str, Any] = {
        "value": value,
        "count": bucket.get("documents", {}).get("doc_count", bucket["doc_count"]),
    }
    enum_option: dict[str, Any] = {}
    if definition is not None and definition.type == "ENUM":
        enum_option = enum_option_map(definition).get(str(value), {})
        result["label"] = enum_option.get("label", str(value))
    if definition is not None and is_hierarchical_field(definition):
        if definition.type == "ENUM":
            parent = enum_option.get("parent_key")
        else:
            separator = definition.hierarchy_separator or "/"
            result["label"] = hierarchy_path_label(str(value), separator)
            parent = hierarchy_path_parent(str(value), separator)
        result.update(
            {
                "parent": parent,
                "has_children": bucket.get("children", {}).get("doc_count", 0) > 0,
            }
        )
    return result


def execute_search(
    client: OpenSearchClient,
    alias_name: str,
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    tenant_id: str,
    matter_id: str,
    query_vector: list[float] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
    source_paths: tuple[str, ...] | None = None,
) -> MatterSearchResponse:
    body = compile_search_request(
        request,
        definitions,
        tenant_id=tenant_id,
        matter_id=matter_id,
        query_vector=query_vector,
        required_filters=required_filters,
    )
    if source_paths is not None:
        body["_source"] = {"includes": list(source_paths)}
    if request.search_mode == "HYBRID":
        client.ensure_rrf_search_pipeline(RRF_SEARCH_PIPELINE)
        raw = client.search(alias_name, body, search_pipeline=RRF_SEARCH_PIPELINE)
    else:
        raw = client.search(alias_name, body)
    total = raw.get("hits", {}).get("total", 0)
    if isinstance(total, dict):
        total = total.get("value", 0)
    hits = [
        {
            "document_id": hit["_id"],
            "score": hit.get("_score"),
            "fields": hit.get("_source") or {},
            "highlights": _hit_highlights(hit),
            "best_passage": _best_passage(hit),
        }
        for hit in raw.get("hits", {}).get("hits", [])
    ]
    catalog = _definition_map(definitions)
    facets = {
        key: [_facet_value(catalog.get(key), bucket) for bucket in _facet_buckets(catalog.get(key), value)]
        for key, value in raw.get("aggregations", {}).items()
    }
    return MatterSearchResponse(
        total=int(total),
        took_ms=int(raw.get("took", 0)),
        timed_out=bool(raw.get("timed_out", False)),
        hits=hits,
        facets=facets,
    )


def execute_facet_values(
    client: OpenSearchClient,
    alias_name: str,
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    field: str,
    tenant_id: str,
    matter_id: str,
    value_query: str | None,
    size: int,
    parent: str | None = None,
    include_values: list[str] | None = None,
    query_vector: list[float] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
) -> MatterFacetValuesResponse:
    if include_values == []:
        return MatterFacetValuesResponse(field=field, values=[], missing_count=0)
    body = compile_facet_values_request(
        request,
        definitions,
        field=field,
        tenant_id=tenant_id,
        matter_id=matter_id,
        value_query=value_query,
        size=size,
        parent=parent,
        include_values=include_values,
        query_vector=query_vector,
        required_filters=required_filters,
    )
    # Aggregation-only requests have no fetch hits for an RRF processor to rewrite.
    # Running the score pipeline with size=0 causes OpenSearch to reject the query/fetch count mismatch.
    raw = client.search(alias_name, body)
    total = raw.get("hits", {}).get("total", 0)
    if isinstance(total, dict):
        total = total.get("value", 0)
    missing_count = raw.get("aggregations", {}).get(f"{field}__missing", {}).get("doc_count", 0)
    definition = _definition_map(definitions).get(field)
    buckets = _facet_buckets(definition, raw.get("aggregations", {}).get(field, {}))
    return MatterFacetValuesResponse(
        field=field,
        values=[_facet_value(definition, bucket) for bucket in buckets],
        missing_count=int(missing_count),
        total_count=int(total),
        has_more=_facet_has_more(definition, raw.get("aggregations", {}).get(field, {})),
    )


def execute_batch_topic_facets(
    client: OpenSearchClient,
    alias_name: str,
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    tenant_id: str,
    matter_id: str,
    batch_id: str,
    taxonomy_id: str,
    query_vector: list[float] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
) -> MatterFacetValuesResponse:
    body = compile_batch_topic_facet_request(
        request,
        definitions,
        tenant_id=tenant_id,
        matter_id=matter_id,
        batch_id=batch_id,
        taxonomy_id=taxonomy_id,
        query_vector=query_vector,
        required_filters=required_filters,
    )
    raw = client.search(alias_name, body)
    buckets = (
        raw.get("aggregations", {})
        .get("batch_topics", {})
        .get("scope", {})
        .get("values", {})
        .get("buckets", [])
    )
    return MatterFacetValuesResponse(
        field="batch_topic",
        values=[{"value": bucket["key"], "count": int(bucket["doc_count"])} for bucket in buckets],
    )


def execute_batch_coding_facets(
    client: OpenSearchClient,
    alias_name: str,
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    definition: MetadataDefinition,
    tenant_id: str,
    matter_id: str,
    batch_id: str,
    run_id: str,
    minimum_confidence: float | None = None,
    maximum_confidence: float | None = None,
    query_vector: list[float] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
) -> MatterFacetValuesResponse:
    body = compile_batch_coding_facet_request(
        request,
        definitions,
        definition=definition,
        tenant_id=tenant_id,
        matter_id=matter_id,
        batch_id=batch_id,
        run_id=run_id,
        minimum_confidence=minimum_confidence,
        maximum_confidence=maximum_confidence,
        query_vector=query_vector,
        required_filters=required_filters,
    )
    raw = client.search(alias_name, body)
    buckets = (
        raw.get("aggregations", {})
        .get("batch_coding", {})
        .get("scope", {})
        .get("values", {})
        .get("buckets", [])
    )
    return MatterFacetValuesResponse(
        field=definition.key,
        values=[_facet_value(definition, bucket) for bucket in buckets],
    )


def execute_date_histogram(
    client: OpenSearchClient,
    alias_name: str,
    request: MatterSearchRequest,
    definitions: list[MetadataDefinition],
    *,
    field: str,
    interval: DateHistogramInterval,
    tenant_id: str,
    matter_id: str,
    query_vector: list[float] | None = None,
    required_filters: list[dict[str, Any]] | None = None,
) -> MatterDateHistogramResponse:
    body = compile_date_histogram_request(
        request,
        definitions,
        field=field,
        interval=interval,
        tenant_id=tenant_id,
        matter_id=matter_id,
        query_vector=query_vector,
        required_filters=required_filters,
    )
    raw = client.search(alias_name, body)
    buckets = raw.get("aggregations", {}).get(field, {}).get("buckets", [])
    return MatterDateHistogramResponse(
        field=field,
        interval=interval,
        buckets=[
            {
                "start": datetime.fromtimestamp(float(bucket["key"]) / 1000, tz=timezone.utc),
                "count": int(bucket["doc_count"]),
            }
            for bucket in buckets
        ],
    )
