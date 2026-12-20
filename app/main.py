from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.agent_events import agent_event_lifespan
from app.config import get_settings
from app.database import engine
from app.database_engine import pool_metrics_snapshot
from app.deployment_policy import load_core_runtime_settings
from app.routers import (
    agent_conversations,
    agents,
    analysis_tasks,
    audit_records,
    auth,
    authorization,
    bulk_tags,
    classification_models,
    clients,
    coding_comparisons,
    coding_history,
    collection_deletions,
    document_metadata,
    entity_relationships,
    fact_exports,
    facts,
    identity_analysis,
    job_executions,
    job_outcomes,
    managed_skills,
    matter_definition_assessments,
    matter_definitions,
    matter_deletions,
    matter_embeddings,
    matter_entities,
    matter_imports,
    matter_templates,
    matter_topics,
    matters,
    mcp,
    metadata,
    metadata_groups,
    notifications,
    provider_usage,
    review_batches,
    review_programs,
    saved_searches,
    search,
    tenants,
)
from artifact_service.api import build_router as build_artifact_router
from artifact_service.auth import get_embedded_artifact_principal

# Load every settings object at import so a development secret outside development stops startup.
load_core_runtime_settings()


@asynccontextmanager
async def core_lifespan(application: FastAPI) -> AsyncIterator[None]:
    async with agent_event_lifespan(), mcp.mcp_lifespan(application, get_settings()):
        yield


app = FastAPI(
    title="Priv-View Core API",
    version="0.1.0",
    description="Phase-one Core API for authentication, hierarchical tenants, clients, matters, and matter metadata definitions.",
    lifespan=core_lifespan,
)


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": f"http_{exc.status_code}", "message": str(exc.detail)}},
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    errors = exc.errors()
    for error in errors:
        if any(field in error["loc"] for field in ("password", "new_password", "refresh_token")):
            error.pop("input", None)
    return JSONResponse(
        status_code=422,
        content=jsonable_encoder(
            {"error": {"code": "validation_error", "message": "Request validation failed", "details": errors}}
        ),
    )


@app.get("/health", tags=["system"])
def health() -> dict:
    metrics = pool_metrics_snapshot(engine)
    return {
        "status": "ok",
        "database_pool": metrics.__dict__ if metrics is not None else None,
    }


app.include_router(auth.router)
app.include_router(mcp.router)
app.include_router(audit_records.router)
app.include_router(authorization.router)
app.include_router(bulk_tags.router)
app.include_router(agents.router)
app.include_router(agent_conversations.router)
app.include_router(tenants.router)
app.include_router(clients.router)
app.include_router(collection_deletions.router)
app.include_router(matters.router)
app.include_router(matter_deletions.router)
app.include_router(analysis_tasks.router)
app.include_router(matter_definitions.router)
app.include_router(matter_imports.router)
app.include_router(matter_embeddings.router)
app.include_router(matter_topics.router)
app.include_router(coding_history.router)
app.include_router(coding_comparisons.router)
app.include_router(document_metadata.router)
app.include_router(job_executions.router)
app.include_router(job_outcomes.router)
app.include_router(metadata.router)
app.include_router(metadata_groups.router)
app.include_router(notifications.router)
app.include_router(provider_usage.router)
app.include_router(provider_usage.matter_router)
app.include_router(matter_templates.router)
app.include_router(saved_searches.router)
app.include_router(review_batches.router)
app.include_router(review_programs.template_router)
app.include_router(review_programs.router)
app.include_router(search.router)
app.include_router(managed_skills.router)
app.include_router(matter_definition_assessments.router)
app.include_router(matter_definition_assessments.guidance_router)
app.include_router(facts.router)
app.include_router(facts.document_router)
app.include_router(matter_entities.router)
app.include_router(entity_relationships.router)
app.include_router(identity_analysis.router)
app.include_router(fact_exports.router)
if get_settings().artifact_mode == "embedded":
    app.include_router(build_artifact_router(get_embedded_artifact_principal))
elif get_settings().artifact_mode == "remote":
    from app.routers import artifact_proxy

    app.include_router(artifact_proxy.router)
else:
    raise RuntimeError("ARTIFACT_MODE must be 'embedded' or 'remote'")
app.include_router(classification_models.router)
