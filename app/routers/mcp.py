import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Generic, TypeVar

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    CallToolRequestParams,
    CallToolResult,
    ErrorData,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
    ToolAnnotations,
)
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.types import Message, Receive, Scope, Send

from app.analysis_task_inspection import (
    AnalysisDocumentResult,
    AnalysisDocumentResultRequest,
    AnalysisTaskCatalog,
    AnalysisTaskCatalogRequest,
    AnalysisTaskRunRequest,
    AnalysisTaskRuns,
    list_existing_analysis_runs,
    list_existing_analysis_tasks,
    read_question_answering_result,
)
from app.analysis_task_launch import AnalysisTaskLaunchReceipt, AnalysisTaskLaunchRequest, start_existing_analysis_task
from app.config import Settings
from app.dependencies import Principal, get_principal
from app.document_text import DocumentTextRequest, DocumentTextResult, read_document_text
from app.family_coding_consistency import (
    FamilyCodingConsistencyPreview,
    FamilyCodingPreviewRequest,
    preview_family_coding,
)
from app.mcp_review_batch_creation import (
    ReviewBatchConfirmation,
    ReviewBatchCreationReceipt,
    ReviewBatchSelectionPreview,
    ReviewBatchSelectionRequest,
    confirm_review_batch_creation,
    preview_review_batch_creation,
)
from app.review_analysis_context import (
    BatchCodingContext,
    BatchCodingContextRequest,
    BatchListRequest,
    BatchPage,
    MatterListRequest,
    MatterPage,
    get_batch_coding_context,
    list_review_matters,
    list_visible_review_batches,
)
from app.search.agent_documents import DocumentSearchPage, DocumentSearchRequest, search_documents

router = APIRouter()
logger = logging.getLogger(__name__)

ToolInput = TypeVar("ToolInput", bound=BaseModel)


@dataclass(frozen=True)
class ApplicationTool(Generic[ToolInput]):
    name: str
    title: str
    description: str
    input_model: type[ToolInput]
    output_model: type[BaseModel]
    execute: Callable[[Principal, ToolInput], BaseModel]
    annotations: ToolAnnotations | None = None

    def descriptor(self) -> Tool:
        return Tool(
            name=self.name,
            title=self.title,
            description=self.description,
            input_schema=self.input_model.model_json_schema(),
            output_schema=self.output_model.model_json_schema(mode="serialization"),
            annotations=self.annotations
            or ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
        )

    def invoke(self, principal: Principal, arguments: dict) -> BaseModel:
        return self.execute(principal, self.input_model.model_validate(arguments))


TOOLS = {
    tool.name: tool
    for tool in (
        ApplicationTool(
            "list_review_matters",
            "List matters",
            "List active matters you can access. Optionally filter by matter name.",
            MatterListRequest,
            MatterPage,
            list_review_matters,
        ),
        ApplicationTool(
            "list_review_batches",
            "List review batches",
            "List review batches visible to you in a matter. Optionally filter by batch name.",
            BatchListRequest,
            BatchPage,
            list_visible_review_batches,
        ),
        ApplicationTool(
            "get_review_batch_coding_context",
            "Get review batch coding context",
            "Find eligible coding fields and your current reviewer revision for a review batch. "
            "A null revision means your reviewer coding has not been started.",
            BatchCodingContextRequest,
            BatchCodingContext,
            get_batch_coding_context,
        ),
        ApplicationTool(
            "search_documents",
            "Search documents",
            "Search an authorized matter or review batch using keyword, semantic, or hybrid search. "
            "Returns document IDs, titles, and short excerpts. Use next_offset to request another page.",
            DocumentSearchRequest,
            DocumentSearchPage,
            search_documents,
        ),
        ApplicationTool(
            "preview_review_batch_creation",
            "Preview selected documents for a review batch",
            "Preview the exact documents selected from search results in the proposed batch order. "
            "Show the operator the batch name and documents and ask for confirmation before creating it.",
            ReviewBatchSelectionRequest,
            ReviewBatchSelectionPreview,
            preview_review_batch_creation,
        ),
        ApplicationTool(
            "confirm_review_batch_creation",
            "Create a confirmed review batch",
            "After the operator confirms the preview, create the batch with its signed preview token. "
            "Returns the batch ID and status. Retry with the same token to get the same batch.",
            ReviewBatchConfirmation,
            ReviewBatchCreationReceipt,
            confirm_review_batch_creation,
            ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
        ),
        ApplicationTool(
            "read_document_text",
            "Read document text",
            "Read a document's preferred text and its source reference. Pass batch_id to preserve batch scope. "
            "The result indicates whether the text exceeded the agent response limit.",
            DocumentTextRequest,
            DocumentTextResult,
            read_document_text,
        ),
        ApplicationTool(
            "list_analysis_tasks",
            "List analysis tasks",
            "Find Analysis Tasks in a matter and see their type, status, and published version.",
            AnalysisTaskCatalogRequest,
            AnalysisTaskCatalog,
            list_existing_analysis_tasks,
        ),
        ApplicationTool(
            "start_analysis_task_run",
            "Start an analysis task run",
            "Queue an existing Analysis Task on a review batch or the whole matter. "
            "Returns the run ID and current status. Call list_analysis_task_runs to check progress. "
            "Fact development uses matter metadata and can update matter facts. "
            "Supported tasks can call configured external providers.",
            AnalysisTaskLaunchRequest,
            AnalysisTaskLaunchReceipt,
            start_existing_analysis_task,
            ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True),
        ),
        ApplicationTool(
            "list_analysis_task_runs",
            "Read analysis task run status",
            "Read recent runs and available result counts for an Analysis Task. Supply run_id to check a specific run.",
            AnalysisTaskRunRequest,
            AnalysisTaskRuns,
            list_existing_analysis_runs,
        ),
        ApplicationTool(
            "get_question_answering_result",
            "Read a question-answering result",
            "Read the saved answers, evidence, and recommendations for one document in a question-answering run.",
            AnalysisDocumentResultRequest,
            AnalysisDocumentResult,
            read_question_answering_result,
        ),
        ApplicationTool(
            "preview_family_coding_consistency",
            "Preview family coding consistency",
            "Find conflicting values in your reviewer coding across documents in the same email family. "
            "Requires a ready batch of up to 500 documents and one single-value Boolean or enum field. "
            "Omit reviewer_revision to use your current coding revision.",
            FamilyCodingPreviewRequest,
            FamilyCodingConsistencyPreview,
            preview_family_coding,
        ),
    )
}


async def list_tools(_: ServerRequestContext, params: PaginatedRequestParams | None) -> ListToolsResult:
    if params is not None and params.cursor is not None:
        raise MCPError(ErrorData(code=INVALID_PARAMS, message="Invalid tool cursor"))
    return ListToolsResult(tools=[tool.descriptor() for tool in TOOLS.values()])


def tool_error(message: str) -> CallToolResult:
    return CallToolResult(is_error=True, content=[TextContent(type="text", text=message)])


async def call_tool(context: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
    tool = TOOLS.get(params.name)
    if tool is None:
        raise MCPError(ErrorData(code=INVALID_PARAMS, message="Unknown tool"))
    request = context.request
    principal = getattr(request.state, "mcp_principal", None) if isinstance(request, Request) else None
    if not isinstance(principal, Principal):
        return tool_error("Authentication required")
    try:
        result = await run_in_threadpool(tool.invoke, principal, params.arguments or {})
    except ValidationError as exc:
        fields = ", ".join(sorted({str(error["loc"][0]) for error in exc.errors()}))
        return tool_error(f"Invalid tool arguments: {fields}")
    except HTTPException as exc:
        return tool_error(f"{exc.status_code}: {exc.detail}")
    except Exception:
        logger.exception("MCP tool %s failed", tool.name)
        return tool_error("Unable to complete the requested operation")
    return CallToolResult(
        structured_content=result.model_dump(mode="json"),
        content=[TextContent(type="text", text=result.model_dump_json())],
    )


@asynccontextmanager
async def mcp_lifespan(app: FastAPI, settings: Settings) -> AsyncIterator[None]:
    app.state.mcp_transport = None
    if not settings.mcp_enabled:
        yield
        return
    manager = StreamableHTTPSessionManager(
        Server("Priv-View", version="1.0", on_list_tools=list_tools, on_call_tool=call_tool),
        stateless=True,
        json_response=True,
        max_request_body_size=16_384,
        security_settings=TransportSecuritySettings(
            allowed_hosts=settings.mcp_allowed_hosts,
            allowed_origins=settings.mcp_allowed_origins,
        ),
    )
    async with manager.run():
        app.state.mcp_transport = manager
        try:
            yield
        finally:
            app.state.mcp_transport = None


class MCPResponse(Response):
    def __init__(self, transport: StreamableHTTPSessionManager) -> None:
        super().__init__()
        self.transport = transport

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_uncached(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), (b"cache-control", b"no-store")]
            await send(message)

        await self.transport.handle_request(scope, receive, send_uncached)


@router.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
async def mcp_endpoint(request: Request, principal: Principal = Depends(get_principal)) -> Response:
    transport = getattr(request.app.state, "mcp_transport", None)
    if transport is None:
        raise HTTPException(status_code=404, detail="MCP endpoint is disabled")
    if request.method != "POST":
        rejected = await TransportSecurityMiddleware(transport.security_settings).validate_request(request)
        return rejected if rejected is not None else Response(status_code=405, headers={"Allow": "POST"})
    request.state.mcp_principal = principal
    return MCPResponse(transport)
